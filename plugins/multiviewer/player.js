/** Position the multiviewer titles over the displayed video without modifying its media track. */
export function mountPlayerOverlay(video, initialData) {
  const style = document.createElement("link");
  style.rel = "stylesheet";
  style.href = new URL("./player.css", import.meta.url);
  document.head.append(style);

  const stage = document.createElement("div");
  stage.className = "multiviewer-player-stage";
  const titles = document.createElement("div");
  titles.className = "multiviewer-player-titles";
  titles.hidden = true;
  video.before(stage);
  stage.append(video, titles);

  const fullscreen = document.createElement("button");
  fullscreen.type = "button";
  fullscreen.className = "button subtle multiviewer-player-fullscreen";
  fullscreen.textContent = "На весь екран";
  fullscreen.hidden = !document.fullscreenEnabled || typeof stage.requestFullscreen !== "function";
  const originalControls = video.getAttribute("controlslist");
  if (!fullscreen.hidden) video.controlsList?.add("nofullscreen");
  stage.after(fullscreen);

  let data = initialData;
  const elements = [];

  /** Fit the title plane to the visible picture, excluding letterboxing. */
  function placeTitles() {
    titles.hidden = !video.videoWidth || !video.videoHeight || !video.clientWidth || !video.clientHeight;
    if (titles.hidden) return;
    const scale = Math.min(video.clientWidth / video.videoWidth, video.clientHeight / video.videoHeight);
    const width = video.videoWidth * scale;
    const height = video.videoHeight * scale;
    Object.assign(titles.style, {
      width: `${width}px`, height: `${height}px`, left: `${(video.clientWidth - width) / 2}px`,
      top: `${(video.clientHeight - height) / 2}px`,
    });
    data.labels.forEach((label, index) => {
      Object.assign(elements[index].style, {
        left: `${label.x / data.width * 100}%`, top: `${label.y / data.height * 100}%`,
        width: `${label.width / data.width * 100}%`, height: `${label.height / data.height * 100}%`,
        fontSize: `${Math.max(9, label.height / data.height * height * 0.67)}px`,
      });
    });
  }

  /** Reconcile names in place so status refreshes do not touch the player or resize controls. */
  function update(next) {
    // Renames leave the title rectangles in place.
    const layoutChanged = data.width !== next.width || data.height !== next.height ||
      elements.length !== next.labels.length || next.labels.some(({ x, y, width, height }, index) => {
        const current = data.labels[index];
        return !current || x !== current.x || y !== current.y || width !== current.width || height !== current.height;
      });
    data = next;
    while (elements.length > data.labels.length) elements.pop().remove();
    data.labels.forEach(({ text }, index) => {
      if (!elements[index]) {
        const title = document.createElement("span");
        elements.push(title);
        titles.append(title);
      }
      if (elements[index].textContent !== text) elements[index].textContent = text;
    });
    if (layoutChanged) placeTitles();
  }

  /** Expand the video and its title plane together when the browser allows fullscreen. */
  function openFullscreen() {
    void stage.requestFullscreen().catch(() => {});
  }

  const observer = new ResizeObserver(placeTitles);
  observer.observe(video);
  video.addEventListener("loadedmetadata", placeTitles);
  video.addEventListener("resize", placeTitles);
  fullscreen.addEventListener("click", openFullscreen);
  update(initialData);
  return {
    update,
    /** Remove the overlay and restore the standard video element when the viewer disconnects. */
    unmount() {
      observer.disconnect();
      video.removeEventListener("loadedmetadata", placeTitles);
      video.removeEventListener("resize", placeTitles);
      fullscreen.removeEventListener("click", openFullscreen);
      if (originalControls === null) video.removeAttribute("controlslist");
      else video.setAttribute("controlslist", originalControls);
      stage.before(video);
      stage.remove();
      fullscreen.remove();
      style.remove();
    },
  };
}
