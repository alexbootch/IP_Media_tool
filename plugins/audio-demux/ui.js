/** Mount the Audio Demux settings panel and describe when its output ports appear. */
export function mount(container) {
  const hint = document.createElement("p");
  hint.className = "node-audio-demux__hint muted";
  hint.textContent = "Моноканали з’являться після отримання сигналу від підключеного входу.";
  container.append(hint);
  return {
    /** Return the empty settings supported by this node. */
    readSettings() { return {}; },
    /** Accept the graph's configuration updates. */
    updateConfig() {},
    /** Accept the graph's capability updates. */
    updateCapabilities() {},
    /** Remove only this node's settings panel. */
    unmount() { hint.remove(); },
  };
}
