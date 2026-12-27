// يجهّز مشروع iOS بعد `npx cap add ios`:
// - يفرض Bundle ID ثابتًا (انظر APP_ID أدناه) على مشروع Xcode المولّد
// - NSPhotoLibraryAddUsageDescription بالعربية (صلاحية الإضافة للاستديو فقط)
// - اسم العرض «نزّلها.»
// - أيقونة التطبيق وشاشة البداية من resources/
// بهذا لا نحتاج رفع مجلد ios/ كاملًا للمستودع؛ يُولَّد وقت البناء.
import { copyFile, access, readFile, writeFile } from "node:fs/promises";
import { execFileSync } from "node:child_process";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const appDir = join(root, "ios", "App", "App");
const plist = join(appDir, "Info.plist");
const PHOTOS_TEXT =
  "يستخدم «نزّلها.» مكتبة الصور لحفظ الفيديو الذي حمّلته مباشرة في الاستديو.";
const DISPLAY_NAME = "نزّلها.";

// ⚠️ هوية التطبيق ثابتة ولا تتغير أبدًا: التجديد المجاني كل 7 أيام
// (AltStore/Sideloadly) ينجح كتحديث فوق التطبيق نفسه فقط بنفس
// Bundle ID؛ تغييره يعني أيقونة مكررة ومسح بيانات التطبيق وسجله.
const APP_ID = "com.nazzilha.app";

async function exists(path) {
  try { await access(path); return true; } catch { return false; }
}

// تحقق: appId في capacitor.config.json يجب أن يطابق APP_ID حرفيًا
const capConfig = JSON.parse(await readFile(join(root, "capacitor.config.json"), "utf8"));
if (capConfig.appId !== APP_ID) {
  console.error(`prepare-ios: appId في capacitor.config.json هو "${capConfig.appId}" ويجب أن يكون "${APP_ID}" ثابتًا للتجديد الآمن. أوقف.`);
  process.exit(1);
}

if (!(await exists(plist))) {
  console.log("prepare-ios: لا يوجد ios/App/App/Info.plist بعد — شغّل `npx cap add ios` أولًا. تخطّي.");
  process.exit(0);
}

// فرض Bundle ID على مشروع Xcode المولّد (يعمل على أي نظام)
const pbxproj = join(root, "ios", "App", "App.xcodeproj", "project.pbxproj");
if (await exists(pbxproj)) {
  const before = await readFile(pbxproj, "utf8");
  const after = before.replace(
    /PRODUCT_BUNDLE_IDENTIFIER = [^;]+;/g,
    `PRODUCT_BUNDLE_IDENTIFIER = ${APP_ID};`
  );
  if (after !== before) await writeFile(pbxproj, after);
  const ids = [...after.matchAll(/PRODUCT_BUNDLE_IDENTIFIER = ([^;]+);/g)].map((m) => m[1].trim());
  if (!ids.length || ids.some((id) => id !== APP_ID)) {
    console.error(`prepare-ios: PRODUCT_BUNDLE_IDENTIFIER في Xcode هو ${JSON.stringify(ids)} ويجب أن يكون "${APP_ID}" فقط. أوقف.`);
    process.exit(1);
  }
  console.log(`prepare-ios: Bundle ID ثابت ${APP_ID} في مشروع Xcode (${ids.length} مواضع)`);
}

if (process.platform === "darwin") {
  const buddy = "/usr/libexec/PlistBuddy";
  const set = (key, value) => {
    try {
      execFileSync(buddy, ["-c", `Set :${key} ${value}`, plist]);
    } catch {
      execFileSync(buddy, ["-c", `Add :${key} string ${value}`, plist]);
    }
  };
  set("NSPhotoLibraryAddUsageDescription", PHOTOS_TEXT);
  set("CFBundleDisplayName", DISPLAY_NAME);
  console.log("prepare-ios: ضُبطت صلاحية الصور واسم العرض في Info.plist");
} else {
  console.log(`prepare-ios: نظام غير macOS — على Mac سيضبط NSPhotoLibraryAddUsageDescription="${PHOTOS_TEXT}" وCFBundleDisplayName="${DISPLAY_NAME}"`);
}

// الأيقونة وشاشة البداية من resources/ إلى كتالوج الأصول
const iconSet = join(appDir, "Assets.xcassets", "AppIcon.appiconset");
if (await exists(iconSet)) {
  await copyFile(join(root, "resources", "icon.png"), join(iconSet, "AppIcon-512@2x.png"));
  console.log("prepare-ios: نُسخت أيقونة التطبيق 1024");
}
const splashSet = join(appDir, "Assets.xcassets", "Splash.imageset");
if (await exists(splashSet)) {
  for (const name of ["splash-2732x2732.png", "splash-2732x2732-1.png", "splash-2732x2732-2.png"]) {
    if (await exists(join(splashSet, name))) {
      await copyFile(join(root, "resources", "splash.png"), join(splashSet, name));
    }
  }
  console.log("prepare-ios: نُسخت شاشة البداية");
}
