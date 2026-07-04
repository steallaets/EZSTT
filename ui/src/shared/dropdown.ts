// Minimal custom dropdown replacing native <select>: a trigger button plus a
// styled options popup. `value` assignment is programmatic and never fires
// onChange; if the value has no matching option (or options haven't loaded
// yet) it falls back to the first option, mirroring native selectedIndex = 0.

export interface DropdownOption {
  value: string;
  label: string;
}

export class Dropdown {
  private host: HTMLElement;
  private trigger: HTMLButtonElement;
  private labelEl: HTMLSpanElement;
  private menu: HTMLDivElement;
  private options: DropdownOption[] = [];
  private current = "";
  private onChange: (value: string) => void;

  constructor(host: HTMLElement, onChange: (value: string) => void) {
    this.host = host;
    this.onChange = onChange;
    host.classList.add("dropdown");

    this.trigger = document.createElement("button");
    this.trigger.type = "button";
    this.trigger.className = "dd-trigger";
    this.trigger.setAttribute("aria-haspopup", "listbox");
    this.trigger.setAttribute("aria-expanded", "false");
    this.labelEl = document.createElement("span");
    this.labelEl.className = "dd-label";
    this.trigger.appendChild(this.labelEl);
    this.trigger.insertAdjacentHTML(
      "beforeend",
      `<svg class="dd-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor"
            stroke-width="2" stroke-linecap="round" stroke-linejoin="round"
            aria-hidden="true"><path d="M19 9l-7 7-7-7"/></svg>`,
    );

    this.menu = document.createElement("div");
    this.menu.className = "dd-menu";
    this.menu.setAttribute("role", "listbox");
    this.menu.hidden = true;

    host.append(this.trigger, this.menu);

    this.trigger.addEventListener("click", () => this.toggle(this.menu.hidden));
    this.trigger.addEventListener("keydown", (ev) => {
      if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
        ev.preventDefault();
        this.step(ev.key === "ArrowDown" ? 1 : -1);
      } else if (ev.key === "Escape") {
        this.toggle(false);
      }
    });
    document.addEventListener("pointerdown", (ev) => {
      if (!this.host.contains(ev.target as Node)) this.toggle(false);
    });
  }

  setOptions(options: DropdownOption[]) {
    this.options = options;
    this.menu.innerHTML = "";
    for (const opt of options) {
      const el = document.createElement("div");
      el.className = "dd-option";
      el.setAttribute("role", "option");
      el.dataset.value = opt.value;
      el.textContent = opt.label;
      el.addEventListener("click", () => {
        this.toggle(false);
        if (opt.value !== this.current) {
          this.value = opt.value;
          this.onChange(opt.value);
        }
      });
      this.menu.appendChild(el);
    }
    this.value = this.current; // re-apply selection (or fall back)
  }

  get value(): string {
    return this.current;
  }

  set value(v: string) {
    // unmatched values fall back to the first option; with no options loaded
    // yet, v stays pending (boot syncs config before the device list resolves)
    const chosen = this.options.find((o) => o.value === v) ?? this.options[0];
    this.current = chosen?.value ?? v;
    this.labelEl.textContent = chosen?.label ?? "";
    for (const el of this.menu.children as HTMLCollectionOf<HTMLElement>) {
      const selected = el.dataset.value === this.current;
      el.classList.toggle("selected", selected);
      el.setAttribute("aria-selected", String(selected));
    }
  }

  private toggle(open: boolean) {
    this.menu.hidden = !open;
    this.host.classList.toggle("open", open);
    this.trigger.setAttribute("aria-expanded", String(open));
    if (open) {
      this.menu.querySelector<HTMLElement>(".selected")?.scrollIntoView({ block: "nearest" });
    }
  }

  private step(dir: 1 | -1) {
    if (this.options.length === 0) return;
    const i = this.options.findIndex((o) => o.value === this.current);
    const next = this.options[Math.min(this.options.length - 1, Math.max(0, i + dir))];
    if (next && next.value !== this.current) {
      this.value = next.value;
      this.onChange(next.value);
    }
  }
}
