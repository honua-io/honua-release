import assert from "node:assert/strict";
import test from "node:test";

import { dropUnlockedDependencies } from "./align-locked-manifest.mjs";

test("drops only dependencies the lockfile does not record", () => {
  const locked = { "@honua/sdk": "^0.2.3", typescript: "^5.9.2" };
  const manifest = {
    dependencies: {
      "@honua/sdk": "^0.2.3",
      "@honua/unlocked": "^0.2.3",
      typescript: "^5.9.2",
    },
  };
  assert.equal(dropUnlockedDependencies(manifest, locked), true);
  assert.deepEqual(manifest.dependencies, locked);
  assert.equal(dropUnlockedDependencies(manifest, locked), false);
  assert.equal(dropUnlockedDependencies({}, locked), false);
});
