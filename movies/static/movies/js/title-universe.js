/* "From the same universe": the button appears only with JavaScript and shows the hidden cards
   in place. Their posters are loading="lazy", so they are requested only now. */
(() => {
  const section = document.querySelector("[data-title-universe]");
  const button = section?.querySelector("[data-universe-more]");
  if (!button) {
    return;
  }
  button.hidden = false;
  button.addEventListener("click", () => {
    const extra = section.querySelectorAll("[data-universe-extra]");
    extra.forEach((item) => {
      item.hidden = false;
    });
    button.setAttribute("aria-expanded", "true");
    button.hidden = true;
    // Keyboard users continue from the first card that was hidden, not from the top of the page.
    extra[0]?.querySelector("a")?.focus();
  });
})();
