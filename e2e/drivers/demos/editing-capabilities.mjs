/*
 * S9-demos-editing — capability manifest parsing and write-lane agreement check, kept pure so
 * they are unit-tested without a browser (drive.test.mjs, run by e2e/test_cloud.py).
 */

const MAX_SNIPPET_LENGTH = 200;

function formatSnippet(raw) {
  return raw.replace(/\s+/g, " ").trim().slice(0, MAX_SNIPPET_LENGTH);
}

function failure(status, snippet, why) {
  return { ok: false, status, snippet, why };
}

function findEditCapability(capabilities) {
  for (const entry of capabilities) {
    if (entry && typeof entry === "object" && entry.id === "edit.features") {
      return entry;
    }
  }
  return null;
}

export async function readEditCapabilityManifest(response) {
  const raw = await response.text();
  const snippet = formatSnippet(raw);
  const displaySnippet = snippet || "<empty>";
  if (!response.ok) {
    const detail = snippet ? `: ${snippet}` : "";
    return failure(response.status, snippet, `capability manifest returned HTTP ${response.status}${detail}`);
  }
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return failure(
      response.status,
      snippet,
      `capability manifest returned invalid JSON (HTTP ${response.status}): ${displaySnippet}`
    );
  }
  if (!Array.isArray(parsed?.capabilities)) {
    return failure(
      response.status,
      snippet,
      `capability manifest JSON is missing a capabilities array (HTTP ${response.status}): ${displaySnippet}`
    );
  }
  const editCap = findEditCapability(parsed.capabilities);
  return { ok: true, status: response.status, advertised: editCap?.available === true, editCap };
}

export async function verifyEditingWriteLane(response, writesChip) {
  const manifestCheck = await readEditCapabilityManifest(response);
  if (!manifestCheck.ok) {
    return {
      ok: false,
      why: `candidate capability manifest check failed: ${manifestCheck.why}`,
      evidence: { writesChip, manifestStatus: manifestCheck.status, manifestSnippet: manifestCheck.snippet },
    };
  }
  const { editCap, advertised } = manifestCheck;
  const claimsLive = /live/i.test(writesChip);
  if (advertised !== claimsLive) {
    return {
      ok: false,
      why: `the page's write lane ("${writesChip}") contradicts the candidate's capability manifest (edit.features available=${advertised})`,
      evidence: { writesChip, editCap },
    };
  }
  return { ok: true, advertised, editCap };
}
