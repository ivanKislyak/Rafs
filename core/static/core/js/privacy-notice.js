(() => {
  const notice = document.querySelector("[data-privacy-notice]");
  if (!notice) {
    return;
  }

  const errorEl = notice.querySelector("[data-privacy-notice-error]");
  const buttons = notice.querySelectorAll("[data-privacy-notice-action]");

  async function answer(action) {
    // Hidden at once and shown again if the server did not save the answer.
    notice.hidden = true;
    errorEl.hidden = true;
    try {
      await apiRequest(notice.dataset.url, {
        method: "POST",
        body: { action: action, version: notice.dataset.version },
      });
      notice.remove();
    } catch (error) {
      const outdated = error instanceof APIError && error.status === 409;
      notice.hidden = false;
      errorEl.textContent = outdated ? notice.dataset.msgOutdated : notice.dataset.msgError;
      errorEl.hidden = false;
    }
  }

  buttons.forEach((button) => {
    button.addEventListener("click", () => answer(button.dataset.privacyNoticeAction));
  });
})();
