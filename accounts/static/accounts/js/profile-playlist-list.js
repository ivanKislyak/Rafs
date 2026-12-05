// Profile playlists as one list (accounts/profile.html): own playlists and, on the own profile, saved ones.
// - Bookmark: save or unsave a playlist without opening it. PUT answers 201/200, DELETE 204.
// - Own profile: an unsaved playlist leaves the list with a short fade, and comes back if DELETE fails.
// - Own profile: All / Mine / Saved filters work on the cards' data-source, with no requests.
// Loaded for signed-in users only; a guest's bookmark is a plain link to the login page.
(() => {
  const root = document.querySelector("[data-playlists]");
  if (!root) {
    return;
  }
  const list = root.querySelector("[data-playlists-list]");
  const countEl = root.querySelector("[data-playlists-count]");
  const errorEl = root.querySelector("[data-bookmark-error]");
  const emptyEl = root.querySelector("[data-playlists-empty]");
  const savedEmptyEl = root.querySelector("[data-saved-empty]");
  const newButton = root.querySelector('[data-action="open-create"]');
  const filterButtons = [...root.querySelectorAll("[data-filter]")];
  const isOwner = root.dataset.isOwner === "true";
  const { msgSaveError, msgUnsaveError, labelSave, labelUnsave } = root.dataset;
  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const LEAVE_MS = 200;
  let filter = "all";

  const items = () => [...list.querySelectorAll("[data-playlist-item]")];
  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function showError(text) {
    errorEl.textContent = text;
    errorEl.hidden = !text;
  }

  // Count, empty texts and the "new playlist" tile follow the current filter.
  function applyFilter() {
    const all = items();
    let shown = 0;
    for (const item of all) {
      const visible = filter === "all" || item.dataset.source === filter;
      item.hidden = !visible;
      shown += visible ? 1 : 0;
    }
    countEl.textContent = shown;
    if (newButton) {
      newButton.hidden = filter === "saved";
    }
    if (emptyEl) {
      emptyEl.hidden = all.length > 0 || filter === "saved";
    }
    if (savedEmptyEl) {
      savedEmptyEl.hidden = !(filter === "saved" && shown === 0);
    }
  }

  function paint(button, saved) {
    const label = saved ? labelUnsave : labelSave;
    button.setAttribute("aria-pressed", String(saved));
    button.setAttribute("aria-label", label);
    button.title = label;
  }

  function replay(button, className) {
    button.classList.remove(className);
    // Force a reflow so the animation restarts on quick repeated clicks.
    void button.offsetWidth;
    button.classList.add(className);
  }

  // After a card leaves, keyboard focus goes to the next visible card, else the previous one, else the heading area.
  function focusAfter(item) {
    const visible = items().filter((other) => !other.hidden && other !== item);
    const index = items().indexOf(item);
    const next = visible.find((other) => items().indexOf(other) > index) ?? visible.at(-1);
    return (
      next?.querySelector(".profile-playlist-card") ?? filterButtons.find((b) => b.dataset.filter === filter) ?? null
    );
  }

  async function toggle(button) {
    const item = button.closest("[data-playlist-item]");
    const wasSaved = button.getAttribute("aria-pressed") === "true";
    // On the own profile every bookmarked card is a saved one: unsaving it takes it off the list.
    const leaves = isOwner && wasSaved;
    const hadFocus = document.activeElement === button;

    // Optimistic: switch at once, roll back if the request fails.
    paint(button, !wasSaved);
    if (!wasSaved) {
      replay(button, "is-popping");
    }
    if (leaves) {
      item.classList.add("is-removing");
    }
    button.disabled = true;
    showError("");
    try {
      await apiRequest(button.dataset.saveUrl, { method: wasSaved ? "DELETE" : "PUT" });
      if (leaves) {
        await wait(reduceMotion.matches ? 0 : LEAVE_MS);
        const target = hadFocus ? focusAfter(item) : null;
        item.remove();
        applyFilter();
        target?.focus();
      }
    } catch (error) {
      paint(button, wasSaved);
      item.classList.remove("is-removing");
      replay(button, "is-failed");
      showError(throttledMessage(error) ?? (wasSaved ? msgUnsaveError : msgSaveError));
    } finally {
      if (button.isConnected) {
        button.disabled = false;
        // A disabled button drops the focus; give it back so Enter/Space can toggle again.
        if (hadFocus) {
          button.focus();
        }
      }
    }
  }

  root.addEventListener("click", (event) => {
    const bookmark = event.target.closest("[data-playlist-bookmark]");
    if (bookmark) {
      // The bookmark sits over the card link: it must not open the playlist.
      event.preventDefault();
      event.stopPropagation();
      toggle(bookmark);
      return;
    }
    const filterButton = event.target.closest("[data-filter]");
    if (filterButton) {
      filter = filterButton.dataset.filter;
      filterButtons.forEach((b) => b.setAttribute("aria-pressed", String(b === filterButton)));
      applyFilter();
    }
  });

  root.addEventListener("animationend", (event) => {
    event.target.closest?.("[data-playlist-bookmark]")?.classList.remove("is-popping", "is-failed");
  });
})();
