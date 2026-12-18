// Copied by `hev work` into the per-run OpenCode config (plugin/hev.js).
// OpenCode plugins can't show a question, so after each response this shows a
// notice; hev asks whether to switch harness once you exit OpenCode.
export const HevPlugin = async ({ client }) => {
  let last = 0;
  return {
    event: async ({ event }) => {
      if (process.env.HEV_ASK !== "1" || !process.env.HEV_STATUS_URL) return;
      if (event.type !== "session.idle") return;
      try {
        // Subagent sessions also go idle; only the main conversation counts.
        const s = await client.session.get({ path: { id: event.properties.sessionID } });
        if (s && s.data && s.data.parentID) return;
      } catch {}
      if (Date.now() - last < 3000) return;
      last = Date.now();
      let st = {};
      try {
        st = await (await fetch(process.env.HEV_STATUS_URL)).json();
      } catch {}
      if (!st.next) return;
      await client.tui.showToast({
        body: {
          title: "hev",
          message: `${st.summary || ""} To switch to ${st.next}, exit OpenCode (/exit); hev will ask.`,
          variant: "info",
          duration: 10000,
        },
      });
    },
  };
};
