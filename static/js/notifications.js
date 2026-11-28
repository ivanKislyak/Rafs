(() => {
  const region = document.querySelector("#site-toast-region");

  if (!region) {
    return;
  }

  const toasts = Array.from(region.querySelectorAll("[data-site-toast]"));
  if (!toasts.length) {
    return;
  }

  // Present the badge first, then preserve every other message.
  const hasAwardTags = (toast) => {
    const tags = new Set((toast.dataset.toastTags || "").split(/\s+/));
    return tags.has("halloween-award-earned") && tags.has("review-or-treat-2026");
  };
  toasts.sort((a, b) => Number(hasAwardTags(b)) - Number(hasAwardTags(a)));
  toasts.forEach((toast) => {
    toast.hidden = true;
  });
  document.documentElement.classList.add("has-toast-js");

  function nextToast() {
    const toast = toasts.shift();
    if (!toast) {
      region.remove();
      return;
    }
    if (
      window.RafsHalloweenAward?.present(toast, () => {
        toast.remove();
        nextToast();
      })
    ) {
      return;
    }
    showToast(toast);
  }

  function showToast(toast) {
    let closeTimer;
    let isClosed = false;

    const closeToast = () => {
      if (isClosed) {
        return;
      }

      isClosed = true;
      window.clearTimeout(closeTimer);
      toast.classList.remove("is-visible");
      toast.classList.add("is-leaving");
      window.setTimeout(() => {
        toast.remove();
        nextToast();
      }, 230);
    };

    toast.hidden = false;
    toast.querySelector("[data-toast-close]")?.addEventListener("click", closeToast);

    window.requestAnimationFrame(() => {
      toast.classList.add("is-visible");
    });

    closeTimer = window.setTimeout(closeToast, 4800);
  }

  nextToast();
})();
