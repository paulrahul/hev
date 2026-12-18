// Loaded by `hev work` into interactive Pi sessions (pi --extension).
// After each response, asks whether to switch to the next harness. The text
// comes from hev's proxy (GET /__hev/status), so it lives in one place.
// Choices are written to HEV_DECISION_FILE; "switch" also closes Pi.
import { writeFileSync } from "node:fs";

export default function (pi) {
  let ask = process.env.HEV_ASK === "1" && !!process.env.HEV_STATUS_URL;

  pi.on("agent_settled", async (event, ctx) => {
    if (!ask || event.aborted || !ctx.hasUI) return;
    let st = {};
    try {
      st = await (await fetch(process.env.HEV_STATUS_URL)).json();
    } catch {}
    if (!st.options) return; // hev has nothing to offer (e.g. only one harness)
    const title = [
      st.summary,
      st.question,
      ...(st.pros || []).map((x) => "  + " + x),
      ...(st.cons || []).map((x) => "  - " + x),
    ].filter(Boolean).join("\n");
    const [keep, sw, quiet] = st.options;
    const choice = await ctx.ui.select(title, st.options);
    if (choice === sw) {
      writeFileSync(process.env.HEV_DECISION_FILE, "switch");
      ctx.shutdown();
    } else if (choice === quiet) {
      ask = false;
      writeFileSync(process.env.HEV_DECISION_FILE, "stop-asking");
    }
    // keep, or Escape: carry on
  });
}
