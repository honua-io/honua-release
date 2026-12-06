import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const migratePackage = "node_modules/@honua/honua-migrate";

export function dropUnlockedDependencies(manifest, lockedDependencies) {
  const dependencies = manifest?.dependencies;
  if (!dependencies) {
    return false;
  }
  const unlocked = Object.keys(dependencies).filter((name) => !Object.hasOwn(lockedDependencies ?? {}, name));
  for (const name of unlocked) {
    delete dependencies[name];
  }
  return unlocked.length > 0;
}

function writeInstalledManifest() {
  const manifestPath = new URL(`./${migratePackage}/package.json`, import.meta.url);
  if (!existsSync(manifestPath)) {
    return;
  }
  const lock = JSON.parse(readFileSync(new URL("./package-lock.json", import.meta.url), "utf8"));
  const manifest = JSON.parse(readFileSync(manifestPath, "utf8"));
  if (!dropUnlockedDependencies(manifest, lock.packages?.[migratePackage]?.dependencies)) {
    return;
  }
  writeFileSync(manifestPath, JSON.stringify(manifest) + "\n");
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  writeInstalledManifest();
}
