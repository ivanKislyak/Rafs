// Bookmarks over the playlist covers on someone else's profile (accounts/profile.html):
// save the playlist to the viewer's library or remove it, without opening the playlist.
// PUT answers 201 (saved) or 200 (already saved), DELETE answers 204: any 2xx is success.
(() => {
  const root = document.querySelector("[data-playlists]");
  const errorEl = root?.querySelector("[data-bookmark-error]");
  if (!root || !errorEl) {
    return;
  }
  const { msgSaveError, msgUnsaveError, labelSave, labelSaved } = root.dataset;

  function paint(button, saved) {
    button.setAttribute("aria-pressed", String(saved));
    button.title = saved ? labelSaved : labelSave;
  }

  function replay(button, className) {
    button.classList.remove(className);
    // Force a reflow so the animation restarts on quick repeated clicks.
    void button.offsetWidth;
    button.classList.add(className);
  }

  function showError(text) {
    errorEl.textContent = text;
    errorEl.hidden = !text;
  }

  async function toggle(button) {
    const wasSaved = button.getAttribute("aria-pressed") === "true";
    const hadFocus = document.activeElement === button;
    // Optimistic: switch at once, roll back if the request fails.
    paint(button, !wasSaved);
    if (!wasSaved) {
      replay(button, "is-popping");
    }
    button.disabled = true;
    showError("");
    try {
      await apiRequest(button.dataset.saveUrl, { method: wasSaved ? "DELETE" : "PUT" });
    } catch (error) {
      paint(button, wasSaved);
      replay(button, "is-failed");
      showError(wasSaved ? msgUnsaveError : msgSaveError);
    } finally {
      button.disabled = false;
      // A disabled button drops the focus; give it back so Enter/Space can toggle again.
      if (hadFocus) {
        button.focus();
      }
    }
  }

  root.addEventListener("click", (event) => {
    const button = event.target.closest("[data-playlist-bookmark]");
    if (!button) {
      return;
    }
    // The bookmark sits over the card link: it must not open the playlist.
    event.preventDefault();
    event.stopPropagation();
    toggle(button);
  });

  root.addEventListener("animationend", (event) => {
    event.target.closest?.("[data-playlist-bookmark]")?.classList.remove("is-popping", "is-failed");
  });
})();
