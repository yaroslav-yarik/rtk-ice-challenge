import { execFileSync } from 'node:child_process';
import { createReadStream, readFileSync, statSync } from 'node:fs';
import { createServer } from 'node:http';
import { resolve } from 'node:path';

const [movie, reports, strideText, portText = '18085'] = process.argv.slice(2);
const stride = Number(strideText);
const port = Number(portText);
if (!movie || !reports || !Number.isInteger(stride) || stride < 1 ||
    !Number.isInteger(port) || port < 1024 || port > 65535) {
  throw new Error('Usage: node server.mjs VIDEO.mp4 READINGS.jsonl STRIDE [PORT]');
}
const video = resolve(movie);
const length = statSync(video).size;
const { frames } = JSON.parse(execFileSync('ffprobe', ['-v', 'error', '-select_streams', 'v:0',
  '-show_entries', 'frame=best_effort_timestamp_time', '-of', 'json', video], { maxBuffer: 8 * 1024 * 1024 }));
const samples = readFileSync(reports, 'utf8').trim().split(/\r?\n/).map((line, index) => {
  const { sample, objects } = JSON.parse(line);
  const time = Number(frames[index * stride]?.best_effort_timestamp_time);
  if (sample !== index || !Number.isFinite(time)) throw new Error(`Invalid frame index at sample ${index}`);
  return { time, objects };
});
const index = new URL('./index.html', import.meta.url);
const data = JSON.stringify(samples);

createServer((request, response) => {
  const head = request.method === 'HEAD';
  if (request.method !== 'GET' && !head) {
    response.writeHead(405, { Allow: 'GET, HEAD' }).end();
    return;
  }
  const path = new URL(request.url, 'http://localhost').pathname;
  if (path === '/' || path === '/readings.json') {
    const body = path === '/' ? readFileSync(index) : data;
    response.writeHead(200, { 'Content-Type': path === '/' ? 'text/html; charset=utf-8' : 'application/json',
      'Cache-Control': 'no-store', 'Content-Length': Buffer.byteLength(body) });
    response.end(head ? undefined : body);
    return;
  }
  if (path !== '/video.mp4') {
    response.writeHead(404).end();
    return;
  }
  const range = request.headers.range;
  const match = range?.match(/^bytes=(\d*)-(\d*)$/);
  const start = match?.[1] ? Number(match[1]) : match?.[2] ? Math.max(0, length - Number(match[2])) : 0;
  const end = match?.[1] && match[2] ? Math.min(length - 1, Number(match[2])) : length - 1;
  if (range && (!match || (!match[1] && !match[2]) || start > end)) {
    response.writeHead(416, { 'Content-Range': `bytes */${length}` }).end();
    return;
  }
  const headers = { 'Content-Type': 'video/mp4', 'Accept-Ranges': 'bytes', 'Content-Length': end - start + 1 };
  if (range) headers['Content-Range'] = `bytes ${start}-${end}/${length}`;
  response.writeHead(range ? 206 : 200, headers);
  if (head) response.end();
  else createReadStream(video, { start, end }).on('error', () => response.destroy()).pipe(response);
}).listen(port, '127.0.0.1', () => console.log(`http://127.0.0.1:${port}/ — ${samples.length} samples`));
