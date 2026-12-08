// Renders a long-form composition: node render-long.mjs props.json assets-dir output LongForm|Thumbnail|Stills|Chunked
// Chunked: renders the video in CHUNK_SECONDS pieces cached in <output dir>/chunks, keyed by a hash of everything that
// can change those frames (props in the window, file stamps, the Remotion source). Only changed chunks re-render; the
// audio renders once (also cached), then ffmpeg joins the chunks without re-encoding and adds the audio.
// Headless Chrome draws on the GPU (gl=angle) by default; RENDER_GL=default lets Chrome decide (CPU).
import {readFile, readdir, mkdtemp, rm, stat, mkdir, writeFile, rename} from 'node:fs/promises';
import {existsSync} from 'node:fs';
import {createHash} from 'node:crypto';
import {spawnSync} from 'node:child_process';
import {tmpdir, cpus} from 'node:os';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {bundle} from '@remotion/bundler';
import {selectComposition, renderMedia, renderStill} from '@remotion/renderer';

const [job, assets, output, id = 'LongForm'] = process.argv.slice(2);
if (!job || !assets || !output) throw new Error('Usage: node render-long.mjs props.json assets-dir output [LongForm|Thumbnail|Stills|Chunked]');
const inputProps = JSON.parse(await readFile(job, 'utf8'));
const root = path.dirname(fileURLToPath(import.meta.url));
const gl = process.env.RENDER_GL === 'default' ? null : (process.env.RENDER_GL || 'angle');  // angle = GPU (RTX 3050): ~30% faster, same frames
const concurrency = Number(process.env.RENDER_CONCURRENCY) || Math.max(2, Math.min(6, cpus().length - 2));
const licence = process.env.REMOTION_LICENSE_KEY ? {licenseKey: process.env.REMOTION_LICENSE_KEY} : {};
const video = {codec: 'h264', pixelFormat: 'yuv420p', crf: 18, x264Preset: process.env.X264_PRESET || 'medium', concurrency,
  offthreadVideoThreads: Number(process.env.OTV_THREADS) || 8, ...licence};  // video decoding was the bottleneck: 8 threads = 2x faster

const progress = (label) => { let last = -1; return ({progress}) => {
  const pct = Math.floor(progress * 100);
  if (pct !== last && pct % 10 === 0) { last = pct; console.log(`${label} ${pct}%`); }
}; };

const sha = (x) => createHash('sha1').update(typeof x === 'string' ? x : JSON.stringify(x)).digest('hex');
async function codeHash() {
  const dir = path.join(root, 'src');
  const files = (await readdir(dir)).sort();
  return sha(await Promise.all(files.map(async (f) => f + sha(await readFile(path.join(dir, f), 'utf8')))));
}
async function stamp(rel) {  // file identity by size + mtime (cheap; a re-cut shot changes both)
  if (!rel) return null;
  try { const s = await stat(path.resolve(assets, rel)); return [rel, s.size, Math.round(s.mtimeMs)]; }
  catch { return [rel, 'missing']; }
}
const ff = process.env.FFMPEG || 'ffmpeg';
function ffmpeg(args) {
  const r = spawnSync(ff, ['-v', 'error', '-y', ...args], {stdio: 'inherit'});
  if (r.status !== 0) throw new Error(`ffmpeg failed: ${args.join(' ')}`);
}

async function chunked(base, composition) {
  const p = inputProps, fps = composition.fps, total = composition.durationInFrames;
  const size = Math.round((Number(process.env.CHUNK_SECONDS) || 30) * fps);
  const dir = path.join(path.dirname(path.resolve(output)), 'chunks');
  await mkdir(dir, {recursive: true});
  const code = await codeHash();
  // things every frame can depend on (mini map, chapter cards, fade-out, compare cover)
  const look = {codec: video.codec, crf: video.crf, x264Preset: video.x264Preset, pixelFormat: video.pixelFormat};  // speed settings stay out of the key
  const global = {code, gl, look, dur: p.durationSeconds, title: p.title, maps: p.maps, chapters: p.chapters,
    intro: p.intro, compares: (p.compares ?? []).map((c) => [c.start, c.dur])};
  const pad = 1;  // seconds: covers the 8-frame cross-fade and overlay fades
  const within = (a, b, s, e) => s < b + pad && e > a - pad;
  const pieces = [];
  let rendered = 0;
  for (let i = 0, from = 0; from < total; i++, from += size) {
    if (process.env.ONLY_CHUNK && i !== Number(process.env.ONLY_CHUNK)) continue;  // speed tests (with CHUNKS_ONLY)
    const to = Math.min(total, from + size) - 1, a = from / fps, b = (to + 1) / fps;
    const shots = p.shots.filter((x) => within(a, b, x.start, x.start + x.dur));
    const compares = (p.compares ?? []).filter((x) => within(a, b, x.start, x.start + x.dur));
    const files = await Promise.all([...shots.map((x) => x.src), ...compares.flatMap((x) => [x.game, x.real])].map(stamp));
    const key = sha({global, from, to, shots, compares, files,
      lowers: p.lowers.filter((x) => within(a, b, x.start, x.start + x.dur)),
      cards: p.cards.filter((x) => within(a, b, x.start, x.start + x.dur)),
      captions: p.captions.filter((x) => within(a, b, x.s, x.e))}).slice(0, 12);
    const name = `chunk_${String(i).padStart(3, '0')}_${key}.mp4`, file = path.join(dir, name);
    pieces.push(file);
    if (existsSync(file)) continue;
    for (const old of (await readdir(dir)).filter((f) => f.startsWith(`chunk_${String(i).padStart(3, '0')}_`))) await rm(path.join(dir, old));
    const t0 = Date.now();
    for (let attempt = 1; ; attempt++) {  // a flaky frame fetch only costs this chunk
      try {
        await renderMedia({...base, ...video, frameRange: [from, to], muted: true, outputLocation: file + '.part.mp4',
          onProgress: progress(`chunk ${i} (${a.toFixed(0)}-${b.toFixed(0)}s)`)});
        break;
      } catch (e) { if (attempt >= 3) throw e; console.log(`chunk ${i} failed (${e.message.split('\n')[0]}), retry ${attempt}`); }
    }
    await rename(file + '.part.mp4', file);
    rendered++;
    console.log(`chunk ${i} rendered in ${((Date.now() - t0) / 1000).toFixed(0)}s`);
  }
  if (process.env.CHUNKS_ONLY) return console.log(`chunks only: ${rendered} rendered`);  // for speed tests
  // audio: narration, music and whooshes for the whole video
  const audioFiles = await Promise.all([p.narration, p.whoosh, ...p.music.map((m) => m.src)].map(stamp));
  const akey = sha({code, dur: p.durationSeconds, music: p.music, vol: p.musicVolume, chapters: p.chapters, intro: p.intro,
    compares: global.compares, audioFiles}).slice(0, 12);
  const audio = path.join(dir, `audio_${akey}.wav`);
  const t1 = Date.now();
  if (!existsSync(audio)) {
    for (const old of (await readdir(dir)).filter((f) => f.startsWith('audio_'))) await rm(path.join(dir, old));
    await renderMedia({...base, codec: 'wav', outputLocation: audio + '.part.wav', ...licence, onProgress: progress('audio')});
    await rename(audio + '.part.wav', audio);
    console.log(`audio rendered in ${((Date.now() - t1) / 1000).toFixed(0)}s`);
  }
  const list = path.join(dir, 'concat.txt');
  await writeFile(list, pieces.map((f) => `file '${f.replace(/\\/g, '/').replace(/'/g, "'\\''")}'`).join('\n'));
  ffmpeg(['-f', 'concat', '-safe', '0', '-i', list, '-i', audio, '-map', '0:v', '-map', '1:a', '-c:v', 'copy',
    '-c:a', 'aac', '-b:a', '192k', '-shortest', '-movflags', '+faststart', path.resolve(output)]);
  console.log(`chunked: ${rendered} of ${pieces.length} chunks rendered, rest from cache -> ${path.resolve(output)}`);
}

const bundleDir = await mkdtemp(path.join(tmpdir(), 'gta-long-'));
try {
  const serveUrl = await bundle({entryPoint: path.join(root, 'src/index.ts'), publicDir: path.resolve(assets), outDir: bundleDir});
  const stills = id === 'Stills';  // STILL_FRAMES=100,200 renders LongForm frames to <output>/frame_N.png
  const comp = stills || id === 'Chunked' ? 'LongForm' : id;
  const chromiumOptions = gl ? {gl} : {};
  const composition = await selectComposition({serveUrl, id: comp, inputProps, timeoutInMilliseconds: 180000, chromiumOptions});
  const base = {serveUrl, composition, inputProps, timeoutInMilliseconds: 180000, chromiumOptions};
  if (stills) for (const fr of (process.env.STILL_FRAMES ?? '0').split(',').map(Number))
    await renderStill({...base, output: path.resolve(output, `frame_${fr}.png`), frame: fr, imageFormat: 'png'});
  else if (id === 'Thumbnail') await renderStill({...base, output: path.resolve(output), frame: 0, imageFormat: 'png'});
  else if (id === 'Chunked') await chunked(base, composition);
  else await renderMedia({...base, ...video, outputLocation: path.resolve(output), audioCodec: 'aac', audioBitrate: '192k',
    onProgress: progress('render')});
} finally {
  await rm(bundleDir, {recursive: true, force: true});
}
