/*
 * S9-demos-geoprocessing — the topology decision and the page's process-description verdict, kept
 * pure so they are unit-tested without a browser (gp-topology.test.mjs, run by e2e/test_cloud.py).
 *
 * The topology is the one harness/lib/common.sh resolve_topology settles, passed in by run.sh as
 * topology_evidence JSON. A cell whose server reports an unavailable durable control plane is a
 * mismatch; every other cell keeps the full live-execution expectation.
 */

/** -> { mode: "live" | "mismatch", why? } */
export function geoprocessingExpectation(topology) {
  if (!topology || typeof topology !== "object") return { mode: "live" };
  if (topology.mismatch) return { mode: "mismatch", why: `topology: ${topology.mismatch}` };
  return { mode: "live" };
}

/**
 * The page's own verdict when it could not load the selected process's description.
 *
 * The pinned honua-site demo (assets/demos/geoprocessing/app.js selectProcess) keeps the Execute
 * button hidden until GET /ogc/processes/processes/{id} answers, and on a failed fetch writes
 * "Could not load schema: <reason>" into #gp-detail-desc. Run 38133126673 (aws-serverless)
 * waited 45 s for a button the page had already decided never to show; this names that decision.
 *   detailDesc — #gp-detail-desc text after the process was selected
 * -> the reason string, or null while the page has not reported a load failure
 */
export function processDetailFailure(detailDesc) {
  const text = String(detailDesc ?? "").trim();
  const match = /^Could not load schema:\s*(.*)$/s.exec(text);
  return match ? `the page could not load the process description: "${text.slice(0, 300)}"` : null;
}
