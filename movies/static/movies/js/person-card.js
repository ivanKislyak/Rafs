// The hover card of the cast and crew block on a title page: portrait, name and roles in this title.
// One card serves every name (a cast can list a thousand people). Nothing is fetched but the portrait,
// and only when the card opens: the name is the link text, the roles are the rows the link is in,
// the portrait URL is the link's data-photo. A phone gets no card: a tap simply opens the person page.
(() => {
  const root = document.querySelector("[data-person-cards]");
  const card = root?.querySelector("#person-card");
  if (!root || !card) {
    return;
  }

  const photoBox = card.querySelector("[data-person-card-photo]");
  const placeholder = photoBox.querySelector(".person-photo-empty");
  const nameEl = card.querySelector("[data-person-card-name]");
  const rolesEl = card.querySelector("[data-person-card-roles]");
  const mouse = window.matchMedia("(hover: hover) and (pointer: fine)");

  const SHOW_DELAY = 200; // ms: the card does not flicker while the pointer crosses the list
  const HIDE_DELAY = 120; // ms: time to move on to the next name without the card closing
  const GAP = 8; // px between the name and the card
  const EDGE = 8; // px the card keeps from the edges of the window

  let img = null; // created on the first portrait, so the page itself has no <img> for it
  let current = null; // the link the card describes
  let pending = null; // the link waiting for SHOW_DELAY
  let dismissed = null; // closed with Esc: stays closed until the pointer or focus leaves it
  let showTimer = 0;
  let hideTimer = 0;

  function personLink(target) {
    const link = target instanceof Element ? target.closest(".title-credits-row dd a") : null;
    return link && root.contains(link) ? link : null;
  }

  function rolesOf(link) {
    const selector = `dd a[href="${CSS.escape(link.getAttribute("href"))}"]`;
    return [...root.querySelectorAll(".title-credits-row")]
      .filter((row) => row.querySelector(selector))
      .map((row) => row.querySelector("dt").textContent.trim())
      .join("\n"); // one role a line (white-space: pre-line)
  }

  function showPlaceholder() {
    if (img) {
      img.hidden = true;
    }
    placeholder.hidden = false;
  }

  function showImage() {
    img.hidden = false;
    placeholder.hidden = true;
  }

  function setPhoto(src) {
    if (!src) {
      showPlaceholder();
      return;
    }
    if (!img) {
      img = document.createElement("img");
      img.className = "person-photo";
      img.alt = ""; // the name is next to it, in the card
      img.width = 60;
      img.height = 90;
      img.decoding = "async";
      img.hidden = true;
      img.addEventListener("load", showImage);
      img.addEventListener("error", showPlaceholder);
      photoBox.prepend(img);
    }
    if (img.dataset.src === src) {
      if (img.complete && img.naturalWidth) {
        showImage();
      }
      return;
    }
    showPlaceholder(); // until the portrait arrives: the slot keeps its size
    img.dataset.src = src;
    // TMDB renditions: w92 is the smallest, a 2x screen asks for w154 (both pass the image proxy).
    img.srcset = src.includes("/w92/") ? `${src} 1x, ${src.replace("/w92/", "/w154/")} 2x` : "";
    img.src = src;
  }

  function place(link) {
    const rect = link.getClientRects()[0] || link.getBoundingClientRect();
    const width = card.offsetWidth;
    const height = card.offsetHeight;
    const viewWidth = document.documentElement.clientWidth;
    const viewHeight = window.innerHeight;
    let top = rect.bottom + GAP;
    if (top + height > viewHeight - EDGE && rect.top - GAP - height >= EDGE) {
      top = rect.top - GAP - height; // no room below: above the name
    }
    const left = Math.max(EDGE, Math.min(rect.left, viewWidth - width - EDGE));
    card.style.top = `${Math.round(top)}px`;
    card.style.left = `${Math.round(left)}px`;
  }

  function show(link) {
    clearTimeout(showTimer);
    clearTimeout(hideTimer);
    pending = null;
    if (current && current !== link) {
      current.removeAttribute("aria-describedby");
    }
    current = link;
    nameEl.textContent = link.textContent.trim();
    rolesEl.textContent = rolesOf(link);
    setPhoto(link.dataset.photo || "");
    link.setAttribute("aria-describedby", card.id);
    card.hidden = false;
    place(link);
  }

  function hide() {
    clearTimeout(showTimer);
    clearTimeout(hideTimer);
    pending = null;
    card.hidden = true;
    if (current) {
      current.removeAttribute("aria-describedby");
      current = null;
    }
  }

  function open(link) {
    if (link === dismissed) {
      return;
    }
    clearTimeout(hideTimer);
    if (!card.hidden) {
      if (link !== current) {
        show(link); // moving from name to name: no second wait
      }
      return;
    }
    if (link !== pending) {
      clearTimeout(showTimer);
      pending = link;
      showTimer = setTimeout(() => show(link), SHOW_DELAY);
    }
  }

  function close(link) {
    if (link === dismissed) {
      dismissed = null;
    }
    clearTimeout(showTimer);
    pending = null;
    clearTimeout(hideTimer);
    hideTimer = setTimeout(hide, HIDE_DELAY);
  }

  root.addEventListener("pointerover", (event) => {
    const link = personLink(event.target);
    if (link && event.pointerType === "mouse" && mouse.matches) {
      open(link);
    }
  });

  root.addEventListener("pointerout", (event) => {
    const link = personLink(event.target);
    if (link && event.pointerType === "mouse" && !link.contains(event.relatedTarget)) {
      close(link);
    }
  });

  // Keyboard: only a visible focus (Tab), not the focus a tap or a click leaves on the link.
  root.addEventListener("focusin", (event) => {
    const link = personLink(event.target);
    if (link && link.matches(":focus-visible")) {
      open(link);
    }
  });

  root.addEventListener("focusout", (event) => {
    const link = personLink(event.target);
    if (link && !(mouse.matches && link.matches(":hover"))) {
      close(link);
    }
  });

  root.addEventListener("click", (event) => {
    if (personLink(event.target)) {
      hide(); // the person page opens
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && (current || pending)) {
      dismissed = current || pending;
      hide();
    }
  });

  // The card is fixed to the window: on scroll it follows its name (Tab scrolls the focused link into
  // view, so closing here would close every keyboard card), and closes once the name leaves the window.
  let frame = 0;
  window.addEventListener(
    "scroll",
    () => {
      if (card.hidden || frame) {
        return;
      }
      frame = requestAnimationFrame(() => {
        frame = 0;
        if (!current) {
          return;
        }
        const rect = current.getBoundingClientRect();
        if (rect.bottom < 0 || rect.top > window.innerHeight) {
          hide();
        } else {
          place(current);
        }
      });
    },
    { passive: true },
  );
  window.addEventListener("resize", hide);
})();
