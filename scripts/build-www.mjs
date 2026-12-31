// يولّد www/ من ملفات الجذر — مصدر واحد للحقيقة بين الموقع والتطبيق.
import { cp, mkdir, rm } from "node:fs/promises";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const www = join(root, "www");

const FILES = [
  "index.html",
  "sw.js",
  "manifest.json",
  "favicon.png",
  "apple-touch-icon.png",
  "icon-192.png",
  "icon-512.png",
];

await rm(www, { recursive: true, force: true });
await mkdir(www, { recursive: true });
for (const file of FILES) {
  await cp(join(root, file), join(www, file));
}
console.log(`www/ جاهز (${FILES.length} ملفات من الجذر)`);
