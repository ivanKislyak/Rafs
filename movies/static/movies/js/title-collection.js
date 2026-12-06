/* "Other parts": open the strip at the current title, with the previous part still in view,
   so the 9th film of a long series is visible at once. Buttons come from js/home-collections.js. */
(() => {
  const track = document.querySelector("[data-title-collection] [data-collection-track]");
  const current = track?.querySelector("[data-collection-current]");
  if (!track || !current) {
    return;
  }
  const target = current.previousElementSibling || current;
  const offset = target.getBoundingClientRect().left - track.getBoundingClientRect().left;
  track.scrollBy({ left: offset, behavior: "instant" });
})();
