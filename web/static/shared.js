export const $ = (selector) => document.querySelector(selector);
export const $$ = (selector) => [...document.querySelectorAll(selector)];
export const el = (tag, props = {}, ...children) => {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
};

// ---------------------------------------------------------------- copy buttons

export async function copy(text, button) {
  const label = button.textContent;
  try {
    await navigator.clipboard.writeText(text);
    button.textContent = "Copied";
  } catch {
    button.textContent = "Press ⌘C";
    getSelection().selectAllChildren(button.parentElement.querySelector("code") ?? $("#token"));
  }
  setTimeout(() => (button.textContent = label), 1600);
}
for (const box of $$(".copy")) {
  const button = el("button", { type: "button", textContent: "Copy" });
  button.addEventListener("click", () => {
    if (button.textContent === "Copy") copy(box.querySelector("code").textContent, button);
  });
  box.append(button);
}

// ------------------------------------------------------------------- the blocks

// The motion is CSS. Showing a scene starts it, so pressing a button, even the
// one already pressed, plays it from the top.
for (const button of $$("[data-scene]")) {
  button.addEventListener("click", () => {
    for (const other of $$("[data-scene]")) {
      other.setAttribute("aria-pressed", other === button);
      document.getElementById(other.dataset.scene).hidden = true;
    }
    const scene = document.getElementById(button.dataset.scene);
    void scene.offsetWidth;
    scene.hidden = false;
  });
}

// ------------------------------------------------------------------------ docs

// The page list can be taller than the window. Keep the open page in view.
const pages = $(".pages");
if (pages) pages.scrollTop = $(".pages [aria-current]").offsetTop - pages.clientHeight / 3;
