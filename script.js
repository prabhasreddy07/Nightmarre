/* ==========================================================================
   CloudBite Frontend Application Logic
   Connects HTML views with Flask REST APIs + persistent localStorage cart
   ========================================================================== */

(() => {
  "use strict";

  const CART_KEY = "cloudbite_cart_v1";
  const TAX_RATE = 0.05;
  const ORDER_FLOW = ["PLACED", "CONFIRMED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"];

  const state = {
    page: document.body.dataset.page || "home",
    cart: loadCart(),
    promo: null,
    tip: 0,
    // Home filters
    cuisine: "all",
    search: "",
    openOnly: false,
    sort: "featured",
    vegBestsellerOnly: false,
    // Restaurant page
    restaurantId: document.body.dataset.restaurantId || "",
    restaurant: null,
    menuItems: [],
    menuCategory: "all",
    menuSearch: "",
    menuVegOnly: false,
    // Orders page
    orderStatus: "ALL",
    orderSearch: "",
    // Admin caches
    adminRestaurants: [],
    adminMenu: [],
    adminOrders: [],
  };

  // ------------------------------------------------------------------------
  // Utilities
  // ------------------------------------------------------------------------
  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatINR(value) {
    const n = Number(value) || 0;
    return `₹${n % 1 === 0 ? n.toFixed(0) : n.toFixed(2)}`;
  }

  function formatTimeAgo(iso) {
    if (!iso) return "";
    const diffSec = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 1000));
    if (diffSec < 60) return "just now";
    const mins = Math.floor(diffSec / 60);
    if (mins < 60) return `${mins}m ago`;
    const hrs = Math.floor(mins / 60);
    if (hrs < 24) return `${hrs}h ago`;
    return new Date(iso).toLocaleDateString();
  }

  function showToast(message, type = "info") {
    const container = document.getElementById("toastContainer");
    if (!container) return;
    const toast = document.createElement("div");
    toast.className = `toast ${type}`;
    toast.textContent = message;
    container.appendChild(toast);
    setTimeout(() => {
      toast.style.opacity = "0";
      toast.style.transition = "opacity 0.25s ease";
      setTimeout(() => toast.remove(), 260);
    }, 3400);
  }

  async function api(url, options = {}) {
    const headers = { ...(options.headers || {}) };
    if (options.body && typeof options.body === "object") {
      headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(options.body);
    }
    const resp = await fetch(url, { ...options, headers });
    let data = {};
    try {
      data = await resp.json();
    } catch (_) {
      data = {};
    }
    if (!resp.ok) {
      throw new Error(data.error || `Request failed (${resp.status})`);
    }
    return data;
  }

  function openModal(modalId) {
    closeAllOverlays();
    const modal = document.getElementById(modalId);
    const overlay = document.getElementById("overlay");
    if (modal && overlay) {
      modal.classList.add("open");
      overlay.classList.add("open");
    }
  }

  function closeModal(modalId) {
    const modal = document.getElementById(modalId);
    if (modal) modal.classList.remove("open");
    if (!document.querySelector(".modal.open, .drawer.open")) {
      document.getElementById("overlay")?.classList.remove("open");
    }
  }

  function closeAllOverlays() {
    document.querySelectorAll(".modal.open, .drawer.open").forEach((el) => el.classList.remove("open"));
    document.getElementById("overlay")?.classList.remove("open");
  }

  // ------------------------------------------------------------------------
  // Persistent Cart State
  // ------------------------------------------------------------------------
  function loadCart() {
    try {
      const saved = JSON.parse(localStorage.getItem(CART_KEY) || "null");
      if (saved && Array.isArray(saved.items)) return saved;
    } catch (_) {
      /* ignore corrupted cart */
    }
    return { restaurant_id: null, restaurant_name: "", delivery_fee: 0, min_order: 0, items: [] };
  }

  function saveCart() {
    localStorage.setItem(CART_KEY, JSON.stringify(state.cart));
    updateCartBadge();
  }

  function updateCartBadge() {
    const count = state.cart.items.reduce((sum, i) => sum + i.qty, 0);
    document.querySelectorAll("#cartBadge").forEach((el) => {
      el.textContent = String(count);
    });
  }

  function getCartTotals() {
    const subtotal = state.cart.items.reduce((sum, i) => sum + Number(i.price) * i.qty, 0);
    const deliveryFee = subtotal > 0 ? Number(state.cart.delivery_fee || 29) : 0;
    const tax = Number((subtotal * TAX_RATE).toFixed(2));
    const discount = state.promo ? Math.min(Number(state.promo.discount || 0), subtotal + deliveryFee) : 0;
    const tip = subtotal > 0 ? Number(state.tip || 0) : 0;
    const total = Math.max(0, subtotal + deliveryFee + tax - discount + tip);
    return { subtotal, deliveryFee, tax, discount, tip, total };
  }

  function addToCart(item, restaurantMeta) {
    if (
      state.cart.restaurant_id &&
      state.cart.restaurant_id !== restaurantMeta.restaurant_id &&
      state.cart.items.length > 0
    ) {
      const ok = window.confirm(
        `Your bag contains items from ${state.cart.restaurant_name}. Replace your bag with items from ${restaurantMeta.name}?`
      );
      if (!ok) return;
      state.cart = { restaurant_id: null, restaurant_name: "", delivery_fee: 0, min_order: 0, items: [] };
      state.promo = null;
    }

    state.cart.restaurant_id = restaurantMeta.restaurant_id;
    state.cart.restaurant_name = restaurantMeta.name;
    state.cart.delivery_fee = Number(restaurantMeta.delivery_fee ?? 29);
    state.cart.min_order = Number(restaurantMeta.min_order ?? 0);

    const existing = state.cart.items.find((i) => i.item_id === item.item_id);
    if (existing) {
      if (existing.qty >= 25) {
        showToast("Maximum quantity per dish is 25.", "error");
        return;
      }
      existing.qty += 1;
    } else {
      state.cart.items.push({
        item_id: item.item_id,
        name: item.name,
        price: Number(item.price),
        is_veg: Boolean(item.is_veg),
        qty: 1,
      });
    }

    saveCart();
    renderCartDrawer();
    if (state.page === "restaurant") renderMenuGrid();
    showToast(`Added ${item.name} to bag`, "success");
  }

  function updateCartQty(itemId, delta) {
    const idx = state.cart.items.findIndex((i) => i.item_id === itemId);
    if (idx === -1) return;
    state.cart.items[idx].qty += delta;
    if (state.cart.items[idx].qty <= 0) {
      state.cart.items.splice(idx, 1);
    }
    if (state.cart.items.length === 0) {
      state.cart = { restaurant_id: null, restaurant_name: "", delivery_fee: 0, min_order: 0, items: [] };
      state.promo = null;
      state.tip = 0;
    }
    saveCart();
    renderCartDrawer();
    if (state.page === "restaurant") renderMenuGrid();
  }

  function renderCartDrawer() {
    const restLabel = document.getElementById("cartRestLabel");
    const body = document.getElementById("cartBody");
    const footer = document.getElementById("cartFooter");
    if (!body || !footer) return;

    if (state.cart.items.length === 0) {
      if (restLabel) restLabel.textContent = "Empty bag";
      body.innerHTML = `
        <div class="empty-state" style="border:none;padding:60px 16px">
          <div style="font-size:2.4rem;margin-bottom:10px">🍽️</div>
          <h3>Your bag is empty</h3>
          <p style="font-size:0.88rem;margin:6px 0 18px">Explore top kitchens and add your favorite dishes.</p>
          <a href="/" class="btn btn-primary btn-sm" id="cartBrowseLink">Browse Restaurants</a>
        </div>`;
      footer.innerHTML = "";
      document.getElementById("cartBrowseLink")?.addEventListener("click", closeAllOverlays);
      return;
    }

    if (restLabel) restLabel.textContent = state.cart.restaurant_name;

    body.innerHTML = `
      <div>
        ${state.cart.items
          .map(
            (i) => `
          <div class="cart-item">
            <div class="cart-item-info">
              <div class="cart-item-title">
                <span class="diet-dot ${i.is_veg ? "" : "non-veg"}"></span>
                <span>${escapeHtml(i.name)}</span>
              </div>
              <div class="cart-item-price">${formatINR(i.price)} × ${i.qty} = <strong>${formatINR(i.price * i.qty)}</strong></div>
            </div>
            <div class="qty-control">
              <button type="button" data-cart-dec="${escapeHtml(i.item_id)}" aria-label="Decrease">−</button>
              <span>${i.qty}</span>
              <button type="button" data-cart-inc="${escapeHtml(i.item_id)}" aria-label="Increase">+</button>
            </div>
          </div>`
          )
          .join("")}
      </div>

      <form class="promo-input-row" id="applyPromoForm">
        <input type="text" id="promoCodeInput" class="text-input" placeholder="Promo code (e.g. CLOUDBITE20)" value="${escapeHtml(state.promo?.code || "")}" />
        <button type="submit" class="btn btn-outline btn-sm">${state.promo ? "Reapply" : "Apply"}</button>
      </form>
      ${
        state.promo
          ? `<div style="display:flex;justify-content:space-between;align-items:center;padding:8px 12px;border-radius:8px;background:var(--green-soft);color:var(--green);font-size:0.8rem;font-weight:700;margin-bottom:10px">
              <span>✓ ${escapeHtml(state.promo.code)} applied (−${formatINR(state.promo.discount)})</span>
              <button type="button" id="removePromoBtn" style="color:var(--red);font-weight:800">Remove</button>
            </div>`
          : ""
      }

      <div style="font-size:0.8rem;font-weight:700;color:var(--ink-secondary);margin-top:12px">Tip your delivery partner</div>
      <div class="tip-row">
        ${[0, 20, 40, 60]
          .map(
            (amt) =>
              `<button type="button" class="tip-chip ${state.tip === amt ? "active" : ""}" data-tip-amt="${amt}">${
                amt === 0 ? "No tip" : `₹${amt}`
              }</button>`
          )
          .join("")}
      </div>
    `;

    const t = getCartTotals();
    const belowMin = t.subtotal < Number(state.cart.min_order || 0);

    footer.innerHTML = `
      <div class="summary-row"><span>Item Subtotal</span><span>${formatINR(t.subtotal)}</span></div>
      <div class="summary-row"><span>Delivery Fee</span><span>${formatINR(t.deliveryFee)}</span></div>
      <div class="summary-row"><span>GST (5%)</span><span>${formatINR(t.tax)}</span></div>
      ${t.discount > 0 ? `<div class="summary-row discount"><span>Promo Discount</span><span>−${formatINR(t.discount)}</span></div>` : ""}
      ${t.tip > 0 ? `<div class="summary-row"><span>Rider Tip</span><span>${formatINR(t.tip)}</span></div>` : ""}
      <div class="summary-row total"><span>To Pay</span><span>${formatINR(t.total)}</span></div>
      ${
        belowMin
          ? `<div style="font-size:0.8rem;color:var(--amber);font-weight:700;margin-bottom:10px">Add ${formatINR(
              state.cart.min_order - t.subtotal
            )} more to meet the minimum order of ${formatINR(state.cart.min_order)}.</div>`
          : ""
      }
      <button type="button" class="btn btn-primary btn-block" id="proceedCheckoutBtn" ${belowMin ? "disabled" : ""}>
        Proceed to Checkout · ${formatINR(t.total)}
      </button>
    `;

    body.querySelectorAll("[data-cart-dec]").forEach((btn) =>
      btn.addEventListener("click", () => updateCartQty(btn.dataset.cartDec, -1))
    );
    body.querySelectorAll("[data-cart-inc]").forEach((btn) =>
      btn.addEventListener("click", () => updateCartQty(btn.dataset.cartInc, 1))
    );
    body.querySelectorAll("[data-tip-amt]").forEach((btn) =>
      btn.addEventListener("click", () => {
        state.tip = Number(btn.dataset.tipAmt);
        renderCartDrawer();
      })
    );
    document.getElementById("removePromoBtn")?.addEventListener("click", () => {
      state.promo = null;
      renderCartDrawer();
    });
    document.getElementById("applyPromoForm")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const code = document.getElementById("promoCodeInput").value.trim().toUpperCase();
      if (!code) return;
      try {
        const res = await api("/api/promos/validate", {
          method: "POST",
          body: { code, subtotal: t.subtotal, restaurant_id: state.cart.restaurant_id },
        });
        state.promo = res.promo;
        showToast(`Promo ${res.promo.code} applied!`, "success");
        renderCartDrawer();
      } catch (err) {
        state.promo = null;
        showToast(err.message, "error");
        renderCartDrawer();
      }
    });
    document.getElementById("proceedCheckoutBtn")?.addEventListener("click", () => {
      const box = document.getElementById("checkoutSummaryBox");
      if (box) {
        box.innerHTML = `
          <div style="display:flex;justify-content:space-between;font-weight:700;margin-bottom:4px">
            <span>${escapeHtml(state.cart.restaurant_name)} (${state.cart.items.reduce((s, i) => s + i.qty, 0)} items)</span>
            <span>${formatINR(t.total)}</span>
          </div>
          <div style="color:var(--ink-muted);font-size:0.8rem">
            ${t.discount > 0 ? `Includes promo ${escapeHtml(state.promo.code)} (−${formatINR(t.discount)}). ` : ""}
            Order confirmation & live milestones sent via SNS notification pipeline.
          </div>`;
      }
      document.getElementById("checkoutError").style.display = "none";
      openModal("checkoutModal");
    });
  }

  function bindGlobalUI() {
    updateCartBadge();

    document.getElementById("mobileMenuBtn")?.addEventListener("click", () => {
      document.getElementById("navLinks")?.classList.toggle("mobile-open");
    });

    document.getElementById("openCartBtn")?.addEventListener("click", () => {
      renderCartDrawer();
      closeAllOverlays();
      document.getElementById("cartDrawer")?.classList.add("open");
      document.getElementById("overlay")?.classList.add("open");
    });

    document.getElementById("closeCartBtn")?.addEventListener("click", closeAllOverlays);
    document.getElementById("overlay")?.addEventListener("click", closeAllOverlays);

    document.querySelectorAll("[data-close-modal]").forEach((btn) => {
      btn.addEventListener("click", () => closeModal(btn.dataset.closeModal));
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") closeAllOverlays();
    });

    // Checkout form submit
    document.getElementById("checkoutForm")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const errBox = document.getElementById("checkoutError");
      const btn = document.getElementById("placeOrderBtn");
      errBox.style.display = "none";
      btn.disabled = true;
      btn.textContent = "Placing order...";

      try {
        const fd = new FormData(e.target);
        const payload = {
          customer_name: fd.get("customer_name"),
          customer_phone: fd.get("customer_phone"),
          customer_email: fd.get("customer_email"),
          delivery_address: fd.get("delivery_address"),
          delivery_notes: fd.get("delivery_notes"),
          payment_method: fd.get("payment_method"),
          restaurant_id: state.cart.restaurant_id,
          promo_code: state.promo?.code || "",
          tip: state.tip || 0,
          items: state.cart.items.map((i) => ({ item_id: i.item_id, qty: i.qty })),
        };
        const res = await api("/api/orders", { method: "POST", body: payload });
        state.cart = { restaurant_id: null, restaurant_name: "", delivery_fee: 0, min_order: 0, items: [] };
        state.promo = null;
        state.tip = 0;
        saveCart();
        closeAllOverlays();
        showToast(`Order #${res.order.order_id} placed! SNS notification dispatched.`, "success");
        setTimeout(() => {
          window.location.href = `/orders?highlight=${encodeURIComponent(res.order.order_id)}`;
        }, 700);
      } catch (err) {
        errBox.textContent = err.message;
        errBox.style.display = "block";
      } finally {
        btn.disabled = false;
        btn.textContent = "Place Order & Notify";
      }
    });
  }

  // ------------------------------------------------------------------------
  // HOME PAGE
  // ------------------------------------------------------------------------
  async function initHomePage() {
    document.querySelectorAll("[data-copy-promo]").forEach((card) => {
      card.addEventListener("click", async () => {
        const code = card.dataset.copyPromo;
        try {
          await navigator.clipboard.writeText(code);
          showToast(`Promo code ${code} copied to clipboard!`, "success");
        } catch (_) {
          showToast(`Use promo code ${code} at checkout!`, "info");
        }
      });
    });

    document.getElementById("heroSearchForm")?.addEventListener("submit", (e) => {
      e.preventDefault();
      state.search = document.getElementById("heroSearchInput").value.trim();
      loadRestaurants();
      document.getElementById("restaurantsSection")?.scrollIntoView({ behavior: "smooth" });
    });

    let searchTimer;
    document.getElementById("heroSearchInput")?.addEventListener("input", (e) => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        state.search = e.target.value.trim();
        loadRestaurants();
      }, 240);
    });

    document.querySelectorAll("[data-quick-search]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const term = btn.dataset.quickSearch;
        document.getElementById("heroSearchInput").value = term;
        state.search = term;
        state.cuisine = "all";
        loadRestaurants();
        document.getElementById("restaurantsSection")?.scrollIntoView({ behavior: "smooth" });
      });
    });

    document.getElementById("openOnlyToggle")?.addEventListener("click", (e) => {
      state.openOnly = !state.openOnly;
      e.currentTarget.classList.toggle("active", state.openOnly);
      loadRestaurants();
    });

    document.getElementById("sortSelect")?.addEventListener("change", (e) => {
      state.sort = e.target.value;
      loadRestaurants();
    });

    document.getElementById("vegBestsellerToggle")?.addEventListener("click", (e) => {
      state.vegBestsellerOnly = !state.vegBestsellerOnly;
      e.currentTarget.classList.toggle("active", state.vegBestsellerOnly);
      loadBestsellers();
    });

    await Promise.all([loadHomeStats(), loadRestaurants(true), loadBestsellers()]);
  }

  async function loadHomeStats() {
    try {
      const stats = await api("/api/stats");
      const r = document.getElementById("heroRestCount");
      const d = document.getElementById("heroDishCount");
      if (r) r.textContent = `${stats.total_restaurants}+`;
      if (d) d.textContent = `${stats.total_menu_items}+`;
    } catch (_) {
      /* ignore non-critical stats error */
    }
  }

  async function loadRestaurants(buildCuisines = false) {
    const grid = document.getElementById("restaurantGrid");
    if (!grid) return;
    const params = new URLSearchParams();
    if (state.search) params.set("q", state.search);
    if (state.cuisine && state.cuisine !== "all") params.set("cuisine", state.cuisine);
    if (state.openOnly) params.set("open_only", "true");
    if (state.sort) params.set("sort", state.sort);

    try {
      const data = await api(`/api/restaurants?${params.toString()}`);
      if (buildCuisines) {
        const group = document.getElementById("cuisineFilters");
        if (group) {
          group.innerHTML =
            `<button type="button" class="chip active" data-cuisine="all">All Cuisines</button>` +
            (data.cuisines || [])
              .map((c) => `<button type="button" class="chip" data-cuisine="${escapeHtml(c)}">${escapeHtml(c)}</button>`)
              .join("");
          group.querySelectorAll(".chip").forEach((chip) => {
            chip.addEventListener("click", () => {
              state.cuisine = chip.dataset.cuisine;
              group.querySelectorAll(".chip").forEach((c) => c.classList.remove("active"));
              chip.classList.add("active");
              loadRestaurants(false);
            });
          });
        }
      }

      const sub = document.getElementById("restaurantCountSubtitle");
      if (sub) {
        sub.textContent = state.search
          ? `Showing ${data.total} kitchen(s) matching "${state.search}".`
          : `Showing ${data.total} hand-picked kitchen(s) ready for delivery.`;
      }

      if (!data.restaurants.length) {
        grid.innerHTML = `
          <div class="empty-state" style="grid-column:1/-1">
            <h3>No kitchens match your filters</h3>
            <p style="margin:6px 0 16px">Try clearing your search term or switching cuisines.</p>
            <button type="button" class="btn btn-outline btn-sm" id="clearRestFiltersBtn">Reset Filters</button>
          </div>`;
        document.getElementById("clearRestFiltersBtn")?.addEventListener("click", () => {
          state.search = "";
          state.cuisine = "all";
          state.openOnly = false;
          document.getElementById("heroSearchInput").value = "";
          document.getElementById("openOnlyToggle")?.classList.remove("active");
          document.querySelectorAll("#cuisineFilters .chip").forEach((c) => c.classList.toggle("active", c.dataset.cuisine === "all"));
          loadRestaurants(false);
        });
        return;
      }

      grid.innerHTML = data.restaurants
        .map(
          (r) => `
        <a href="/restaurant/${encodeURIComponent(r.restaurant_id)}" class="rest-card">
          <div class="rest-img-wrap">
            <img src="${escapeHtml(r.image_url)}" alt="${escapeHtml(r.name)}" loading="lazy" />
            <div class="rest-badges">
              ${r.featured ? `<span class="badge badge-featured">★ Featured</span>` : `<span></span>`}
              <span class="badge ${r.is_open ? "badge-open" : "badge-closed"}">${r.is_open ? "Open" : "Closed"}</span>
            </div>
            <span class="badge-eta">${r.delivery_time_mins} mins</span>
          </div>
          <div class="rest-body">
            <div class="rest-top-row">
              <div class="rest-name">${escapeHtml(r.name)}</div>
              <span class="rating-pill">★ ${Number(r.rating).toFixed(1)}</span>
            </div>
            <div class="rest-meta">${escapeHtml(r.cuisine)} · ${escapeHtml(r.price_tier)} · ${r.menu_count || 0} dishes</div>
            <p class="rest-tagline">${escapeHtml(r.tagline)}</p>
            <div class="rest-tags">
              ${(r.tags || []).slice(0, 3).map((t) => `<span class="rest-tag">${escapeHtml(t)}</span>`).join("")}
            </div>
            <div class="rest-footer">
              <span>Fee ${formatINR(r.delivery_fee)} · Min ${formatINR(r.min_order)}</span>
              <span class="rest-cta">View Menu →</span>
            </div>
          </div>
        </a>`
        )
        .join("");
    } catch (err) {
      grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1"><h3>Could not load restaurants</h3><p>${escapeHtml(err.message)}</p></div>`;
    }
  }

  async function loadBestsellers() {
    const grid = document.getElementById("bestsellerGrid");
    if (!grid) return;
    try {
      const params = new URLSearchParams({ bestseller: "true" });
      if (state.vegBestsellerOnly) params.set("veg_only", "true");
      const [menuRes, restRes] = await Promise.all([api(`/api/menu?${params.toString()}`), api("/api/restaurants")]);
      const restMap = Object.fromEntries((restRes.restaurants || []).map((r) => [r.restaurant_id, r]));
      const items = (menuRes.items || []).slice(0, 8);

      if (!items.length) {
        grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1"><h3>No dishes found</h3></div>`;
        return;
      }

      grid.innerHTML = items
        .map(
          (m) => `
        <div class="dish-mini-card">
          <div class="dish-mini-img">
            <img src="${escapeHtml(m.image_url)}" alt="${escapeHtml(m.name)}" loading="lazy" />
          </div>
          <div class="dish-mini-body">
            <div style="display:flex;align-items:center;gap:6px;margin-bottom:5px">
              <span class="diet-dot ${m.is_veg ? "" : "non-veg"}"></span>
              <span style="font-size:0.72rem;font-weight:700;color:var(--accent)">BESTSELLER</span>
            </div>
            <div class="dish-mini-title">${escapeHtml(m.name)}</div>
            <a href="/restaurant/${encodeURIComponent(m.restaurant_id)}" class="dish-mini-rest">${escapeHtml(m.restaurant_name)} · ${m.delivery_time_mins} mins</a>
            <div class="dish-mini-footer">
              <span class="price">${formatINR(m.price)}</span>
              <button type="button" class="btn btn-soft btn-sm" data-quick-add="${escapeHtml(m.item_id)}">+ Add</button>
            </div>
          </div>
        </div>`
        )
        .join("");

      grid.querySelectorAll("[data-quick-add]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const item = items.find((i) => i.item_id === btn.dataset.quickAdd);
          const rest = restMap[item?.restaurant_id];
          if (item && rest) addToCart(item, rest);
        });
      });
    } catch (_) {
      grid.innerHTML = "";
    }
  }

  // ------------------------------------------------------------------------
  // RESTAURANT MENU PAGE
  // ------------------------------------------------------------------------
  async function initRestaurantPage() {
    if (!state.restaurantId) return;
    try {
      const data = await api(`/api/restaurants/${encodeURIComponent(state.restaurantId)}`);
      state.restaurant = data.restaurant;
      state.menuItems = data.menu || [];

      const chipGroup = document.getElementById("menuCategoryChips");
      if (chipGroup) {
        chipGroup.innerHTML =
          `<button type="button" class="chip active" data-category="all">All Dishes (${state.menuItems.length})</button>` +
          (data.categories || [])
            .map((c) => `<button type="button" class="chip" data-category="${escapeHtml(c)}">${escapeHtml(c)}</button>`)
            .join("");
        chipGroup.querySelectorAll(".chip").forEach((chip) => {
          chip.addEventListener("click", () => {
            state.menuCategory = chip.dataset.category;
            chipGroup.querySelectorAll(".chip").forEach((c) => c.classList.remove("active"));
            chip.classList.add("active");
            renderMenuGrid();
          });
        });
      }

      document.getElementById("menuSearchInput")?.addEventListener("input", (e) => {
        state.menuSearch = e.target.value.trim().toLowerCase();
        renderMenuGrid();
      });

      document.getElementById("menuVegToggle")?.addEventListener("click", (e) => {
        state.menuVegOnly = !state.menuVegOnly;
        e.currentTarget.classList.toggle("active", state.menuVegOnly);
        renderMenuGrid();
      });

      renderMenuGrid();
    } catch (err) {
      document.getElementById("menuGrid").innerHTML = `<div class="empty-state" style="grid-column:1/-1"><h3>Failed to load menu</h3><p>${escapeHtml(err.message)}</p></div>`;
    }
  }

  function renderMenuGrid() {
    const grid = document.getElementById("menuGrid");
    if (!grid || !state.restaurant) return;

    const filtered = state.menuItems.filter((m) => {
      if (state.menuCategory !== "all" && m.category !== state.menuCategory) return false;
      if (state.menuVegOnly && !m.is_veg) return false;
      if (state.menuSearch && !`${m.name} ${m.description} ${m.category}`.toLowerCase().includes(state.menuSearch)) {
        return false;
      }
      return true;
    });

    if (!filtered.length) {
      grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1"><h3>No dishes match your filter</h3><p>Try another category or toggle off Veg Only.</p></div>`;
      return;
    }

    const cartMatch = state.cart.restaurant_id === state.restaurant.restaurant_id;

    grid.innerHTML = filtered
      .map((m) => {
        const inCart = cartMatch ? state.cart.items.find((i) => i.item_id === m.item_id) : null;
        return `
        <div class="menu-card ${m.is_available ? "" : "unavailable"}">
          <div class="menu-card-info">
            <div class="menu-card-badges">
              <span class="diet-dot ${m.is_veg ? "" : "non-veg"}"></span>
              ${m.is_bestseller ? `<span class="badge" style="background:var(--accent-soft);color:var(--accent)">★ Bestseller</span>` : ""}
              ${m.spice_level && m.spice_level !== "None" ? `<span class="badge" style="background:var(--amber-soft);color:var(--amber)">🌶 ${escapeHtml(m.spice_level)}</span>` : ""}
              ${!m.is_available ? `<span class="badge badge-closed">Sold Out</span>` : ""}
            </div>
            <h3>${escapeHtml(m.name)}</h3>
            <p>${escapeHtml(m.description)}</p>
            <div class="menu-meta-row">
              <strong class="price" style="color:var(--ink)">${formatINR(m.price)}</strong>
              <span>· ${m.calories || 0} kcal</span>
              <span>· ${m.prep_time_mins || 15} mins</span>
              <span>· ★ ${Number(m.rating || 4.6).toFixed(1)}</span>
            </div>
          </div>
          <div class="menu-card-side">
            <img src="${escapeHtml(m.image_url)}" alt="${escapeHtml(m.name)}" loading="lazy" />
            ${
              !m.is_available
                ? `<button type="button" class="btn btn-outline btn-sm" disabled>Unavailable</button>`
                : inCart
                ? `<div class="qty-control">
                    <button type="button" data-menu-dec="${escapeHtml(m.item_id)}">−</button>
                    <span>${inCart.qty}</span>
                    <button type="button" data-menu-inc="${escapeHtml(m.item_id)}">+</button>
                  </div>`
                : `<button type="button" class="btn btn-primary btn-sm" style="width:100%" data-menu-add="${escapeHtml(m.item_id)}">+ Add</button>`
            }
          </div>
        </div>`;
      })
      .join("");

    grid.querySelectorAll("[data-menu-add]").forEach((btn) =>
      btn.addEventListener("click", () => {
        const item = state.menuItems.find((i) => i.item_id === btn.dataset.menuAdd);
        if (item) addToCart(item, state.restaurant);
      })
    );
    grid.querySelectorAll("[data-menu-dec]").forEach((btn) =>
      btn.addEventListener("click", () => updateCartQty(btn.dataset.menuDec, -1))
    );
    grid.querySelectorAll("[data-menu-inc]").forEach((btn) =>
      btn.addEventListener("click", () => updateCartQty(btn.dataset.menuInc, 1))
    );
  }

  // ------------------------------------------------------------------------
  // ORDERS TRACKING PAGE
  // ------------------------------------------------------------------------
  async function initOrdersPage() {
    document.querySelectorAll("#orderStatusFilters .chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        state.orderStatus = chip.dataset.status;
        document.querySelectorAll("#orderStatusFilters .chip").forEach((c) => c.classList.remove("active"));
        chip.classList.add("active");
        loadOrdersPageData();
      });
    });

    let t;
    document.getElementById("orderSearchInput")?.addEventListener("input", (e) => {
      clearTimeout(t);
      t = setTimeout(() => {
        state.orderSearch = e.target.value.trim();
        loadOrdersPageData();
      }, 240);
    });

    document.getElementById("refreshOrdersBtn")?.addEventListener("click", () => {
      loadOrdersPageData();
      showToast("Order statuses refreshed", "info");
    });

    await loadOrdersPageData();
  }

  function renderNotificationsMarkup(notifs) {
    if (!notifs.length) {
      return `<div class="empty-state" style="padding:24px"><p>No SNS notifications recorded yet.</p></div>`;
    }
    return notifs
      .map(
        (n) => `
      <div class="notif-item">
        <div class="notif-top">
          <strong>${escapeHtml(n.event_type)}</strong>
          <span class="notif-channel ${n.channel === "AWS_SNS" ? "live" : ""}">${
          n.channel === "AWS_SNS" ? "AWS SNS" : "SIMULATED"
        }</span>
        </div>
        <div style="font-weight:700;font-size:0.84rem">${escapeHtml(n.subject)}</div>
        <p>${escapeHtml(n.message)}</p>
        <div style="display:flex;justify-content:space-between;margin-top:6px">
          <span class="notif-time">${escapeHtml(n.order_id ? `Order #${n.order_id}` : "System")}</span>
          <span class="notif-time">${formatTimeAgo(n.timestamp)}</span>
        </div>
      </div>`
      )
      .join("");
  }

  async function loadOrdersPageData() {
    const container = document.getElementById("ordersListContainer");
    const notifList = document.getElementById("ordersNotifList");
    if (!container) return;

    const params = new URLSearchParams();
    if (state.orderStatus !== "ALL") params.set("status", state.orderStatus);
    if (state.orderSearch) params.set("q", state.orderSearch);

    try {
      const [ordersRes, notifRes] = await Promise.all([
        api(`/api/orders?${params.toString()}`),
        api("/api/notifications?limit=25"),
      ]);

      if (notifList) {
        notifList.innerHTML = renderNotificationsMarkup(notifRes.notifications || []);
      }

      const orders = ordersRes.orders || [];
      const highlight = new URLSearchParams(window.location.search).get("highlight");

      if (!orders.length) {
        container.innerHTML = `
          <div class="empty-state">
            <h3>No orders found</h3>
            <p style="margin:6px 0 16px">Place your first order from any kitchen to track it live here.</p>
            <a href="/" class="btn btn-primary btn-sm">Explore Kitchens</a>
          </div>`;
        return;
      }

      container.innerHTML = orders
        .map((o) => {
          const stepIdx = ORDER_FLOW.indexOf(o.status);
          const cancellable = o.status === "PLACED" || o.status === "CONFIRMED";
          const isHighlighted = highlight && highlight === o.order_id;
          return `
          <article class="order-card" style="${isHighlighted ? "border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft)" : ""}">
            <div class="order-header">
              <div>
                <div class="order-id">#${escapeHtml(o.order_id)} · ${escapeHtml(o.restaurant_name)}</div>
                <div class="order-sub">${escapeHtml(o.customer_name)} · ${escapeHtml(o.payment_method)} · ${formatTimeAgo(o.created_at)}</div>
              </div>
              <span class="status-badge status-${escapeHtml(o.status)}">${escapeHtml(o.status.replace(/_/g, " "))}</span>
            </div>

            ${
              o.status !== "CANCELLED"
                ? `<div class="stepper">
                    ${ORDER_FLOW.map((step, idx) => {
                      const cls = idx < stepIdx ? "done" : idx === stepIdx ? "current" : "";
                      return `<div class="step ${cls}">
                        <div class="step-bar"></div>
                        <div class="step-label">${step.replace(/_/g, " ")}</div>
                      </div>`;
                    }).join("")}
                  </div>`
                : `<div style="padding:10px 14px;border-radius:8px;background:var(--red-soft);color:var(--red);font-size:0.84rem;font-weight:600;margin-bottom:14px">This order was cancelled.</div>`
            }

            <div class="order-items-list">
              ${(o.items || [])
                .map(
                  (i) => `
                <div class="order-item-row">
                  <span>${i.qty}× ${escapeHtml(i.name)}</span>
                  <strong>${formatINR(i.subtotal)}</strong>
                </div>`
                )
                .join("")}
            </div>

            <div class="order-footer">
              <div>
                <strong style="font-size:1.05rem">${formatINR(o.total)}</strong>
                ${o.promo_code ? `<span class="badge badge-open" style="margin-left:8px">${escapeHtml(o.promo_code)}</span>` : ""}
              </div>
              <div class="order-actions">
                <button type="button" class="btn btn-outline btn-sm" data-view-order="${escapeHtml(o.order_id)}">Timeline & SNS</button>
                ${cancellable ? `<button type="button" class="btn btn-danger btn-sm" data-cancel-order="${escapeHtml(o.order_id)}">Cancel</button>` : ""}
              </div>
            </div>
          </article>`;
        })
        .join("");

      container.querySelectorAll("[data-view-order]").forEach((btn) =>
        btn.addEventListener("click", () => viewOrderDetail(btn.dataset.viewOrder))
      );
      container.querySelectorAll("[data-cancel-order]").forEach((btn) =>
        btn.addEventListener("click", () => cancelOrder(btn.dataset.cancelOrder))
      );
    } catch (err) {
      container.innerHTML = `<div class="empty-state"><h3>Error loading orders</h3><p>${escapeHtml(err.message)}</p></div>`;
    }
  }

  async function viewOrderDetail(orderId) {
    try {
      const data = await api(`/api/orders/${encodeURIComponent(orderId)}`);
      const o = data.order;
      document.getElementById("orderDetailTitle").textContent = `Order #${o.order_id}`;
      document.getElementById("orderDetailBody").innerHTML = `
        <div class="kv-list" style="margin-bottom:18px">
          <div class="kv-row"><span>Restaurant</span><strong>${escapeHtml(o.restaurant_name)}</strong></div>
          <div class="kv-row"><span>Customer</span><strong>${escapeHtml(o.customer_name)} (${escapeHtml(o.customer_phone)})</strong></div>
          <div class="kv-row"><span>Email</span><strong>${escapeHtml(o.customer_email)}</strong></div>
          <div class="kv-row"><span>Delivery Address</span><strong>${escapeHtml(o.delivery_address)}</strong></div>
          <div class="kv-row"><span>Payment</span><strong>${escapeHtml(o.payment_method)} · ${formatINR(o.total)}</strong></div>
        </div>
        <h4 style="margin-bottom:10px;font-size:0.9rem">Status History</h4>
        <div class="notif-list" style="margin-bottom:18px;max-height:200px">
          ${(o.status_history || [])
            .slice()
            .reverse()
            .map(
              (h) => `
            <div class="notif-item">
              <div class="notif-top">
                <span class="status-badge status-${escapeHtml(h.status)}">${escapeHtml(h.status.replace(/_/g, " "))}</span>
                <span class="notif-time">${new Date(h.timestamp).toLocaleString()}</span>
              </div>
              <p>${escapeHtml(h.note)}</p>
            </div>`
            )
            .join("")}
        </div>
        <h4 style="margin-bottom:10px;font-size:0.9rem">SNS Events for #${escapeHtml(o.order_id)}</h4>
        <div class="notif-list" style="max-height:180px">
          ${renderNotificationsMarkup(data.notifications || [])}
        </div>
      `;
      openModal("orderDetailModal");
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function cancelOrder(orderId) {
    if (!window.confirm(`Cancel order #${orderId}? An SNS cancellation event will be published.`)) return;
    try {
      const res = await api(`/api/orders/${encodeURIComponent(orderId)}/cancel`, {
        method: "POST",
        body: { reason: "Cancelled by customer from Track Orders page." },
      });
      showToast(res.message, "success");
      loadOrdersPageData();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  // ------------------------------------------------------------------------
  // ADMIN OPERATIONS CONSOLE
  // ------------------------------------------------------------------------
  async function initAdminPage() {
    // Tabs
    const tabBtns = document.querySelectorAll(".tab-btn");
    const activateTab = (tabName) => {
      tabBtns.forEach((b) => b.classList.toggle("active", b.dataset.tab === tabName));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tabName}`));
    };
    tabBtns.forEach((btn) =>
      btn.addEventListener("click", () => {
        activateTab(btn.dataset.tab);
        window.location.hash = btn.dataset.tab;
      })
    );
    const hashTab = window.location.hash.replace("#", "");
    if (["orders", "restaurants", "menu", "diagnostics"].includes(hashTab)) {
      activateTab(hashTab);
    }

    // Modal triggers
    document.getElementById("addRestModalBtn")?.addEventListener("click", () => openRestaurantModal());
    document.getElementById("addRestTabBtn")?.addEventListener("click", () => openRestaurantModal());
    document.getElementById("addMenuModalBtn")?.addEventListener("click", () => openMenuModal());
    document.getElementById("addMenuTabBtn")?.addEventListener("click", () => openMenuModal());

    document.getElementById("adminMenuRestFilter")?.addEventListener("change", renderAdminMenuTable);
    document.getElementById("refreshDiagBtn")?.addEventListener("click", loadAdminDiagnostics);

    document.getElementById("restaurantForm")?.addEventListener("submit", handleSaveRestaurant);
    document.getElementById("menuForm")?.addEventListener("submit", handleSaveMenuItem);
    document.getElementById("testSnsForm")?.addEventListener("submit", handleTestSns);
    document.getElementById("resetDemoBtn")?.addEventListener("click", handleResetDemo);

    await refreshAllAdminData();
  }

  async function refreshAllAdminData() {
    try {
      const [stats, restRes, menuRes, orderRes] = await Promise.all([
        api("/api/stats"),
        api("/api/restaurants"),
        api("/api/menu"),
        api("/api/orders"),
      ]);

      state.adminRestaurants = restRes.restaurants || [];
      state.adminMenu = menuRes.items || [];
      state.adminOrders = orderRes.orders || [];

      document.getElementById("kpiRestaurants").textContent = stats.total_restaurants;
      document.getElementById("kpiOpenRest").textContent = `${stats.open_restaurants} open right now`;
      document.getElementById("kpiMenu").textContent = stats.total_menu_items;
      document.getElementById("kpiMenuAvail").textContent = `${stats.available_menu_items} available`;
      document.getElementById("kpiRevenue").textContent = formatINR(stats.total_revenue);
      document.getElementById("kpiOrders").textContent = `${stats.total_orders} orders · ${stats.active_orders} active`;
      document.getElementById("kpiNotifications").textContent = stats.sns_notifications_sent;

      // Populate restaurant dropdowns
      const filterSelect = document.getElementById("adminMenuRestFilter");
      const currentFilter = filterSelect?.value || "";
      if (filterSelect) {
        filterSelect.innerHTML =
          `<option value="">All Restaurants</option>` +
          state.adminRestaurants
            .map((r) => `<option value="${escapeHtml(r.restaurant_id)}">${escapeHtml(r.name)}</option>`)
            .join("");
        filterSelect.value = currentFilter;
      }

      renderAdminOrdersTable();
      renderAdminRestaurantsTable();
      renderAdminMenuTable();
      await loadAdminDiagnostics();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function renderAdminOrdersTable() {
    const body = document.getElementById("adminOrdersBody");
    if (!body) return;
    const nextAction = {
      PLACED: { status: "CONFIRMED", label: "Confirm Order" },
      CONFIRMED: { status: "PREPARING", label: "Start Preparing" },
      PREPARING: { status: "OUT_FOR_DELIVERY", label: "Dispatch Rider" },
      OUT_FOR_DELIVERY: { status: "DELIVERED", label: "Mark Delivered" },
    };

    if (!state.adminOrders.length) {
      body.innerHTML = `<tr><td colspan="6" style="text-align:center;color:var(--ink-muted);padding:32px">No orders yet.</td></tr>`;
      return;
    }

    body.innerHTML = state.adminOrders
      .map((o) => {
        const next = nextAction[o.status];
        const canCancel = o.status === "PLACED" || o.status === "CONFIRMED";
        return `
        <tr>
          <td><strong>#${escapeHtml(o.order_id)}</strong><div class="notif-time">${formatTimeAgo(o.created_at)}</div></td>
          <td>${escapeHtml(o.customer_name)}<div class="notif-time">${escapeHtml(o.payment_method)}</div></td>
          <td>${escapeHtml(o.restaurant_name)}</td>
          <td><strong>${formatINR(o.total)}</strong></td>
          <td><span class="status-badge status-${escapeHtml(o.status)}">${escapeHtml(o.status.replace(/_/g, " "))}</span></td>
          <td>
            <div class="table-actions">
              ${next ? `<button type="button" class="btn btn-primary btn-sm" data-advance-order="${escapeHtml(o.order_id)}" data-next-status="${next.status}">${next.label}</button>` : ""}
              ${canCancel ? `<button type="button" class="btn btn-danger btn-sm" data-admin-cancel="${escapeHtml(o.order_id)}">Cancel</button>` : ""}
              ${!next && !canCancel ? `<span style="font-size:0.8rem;color:var(--ink-muted)">Completed</span>` : ""}
            </div>
          </td>
        </tr>`;
      })
      .join("");

    body.querySelectorAll("[data-advance-order]").forEach((btn) =>
      btn.addEventListener("click", async () => {
        try {
          const res = await api(`/api/orders/${encodeURIComponent(btn.dataset.advanceOrder)}/status`, {
            method: "PATCH",
            body: { status: btn.dataset.nextStatus },
          });
          showToast(`${res.message} (SNS event sent)`, "success");
          await refreshAllAdminData();
        } catch (err) {
          showToast(err.message, "error");
        }
      })
    );

    body.querySelectorAll("[data-admin-cancel]").forEach((btn) =>
      btn.addEventListener("click", async () => {
        if (!window.confirm(`Cancel order #${btn.dataset.adminCancel}?`)) return;
        try {
          const res = await api(`/api/orders/${encodeURIComponent(btn.dataset.adminCancel)}/cancel`, {
            method: "POST",
            body: { reason: "Cancelled by operations console." },
          });
          showToast(res.message, "success");
          await refreshAllAdminData();
        } catch (err) {
          showToast(err.message, "error");
        }
      })
    );
  }

  function renderAdminRestaurantsTable() {
    const body = document.getElementById("adminRestaurantsBody");
    if (!body) return;
    body.innerHTML = state.adminRestaurants
      .map(
        (r) => `
      <tr>
        <td>
          <strong><a href="/restaurant/${encodeURIComponent(r.restaurant_id)}" style="color:var(--ink)">${escapeHtml(r.name)}</a></strong>
          <div class="notif-time">${escapeHtml(r.address)}</div>
        </td>
        <td>${escapeHtml(r.cuisine)}</td>
        <td>★ ${Number(r.rating).toFixed(1)}</td>
        <td>${r.delivery_time_mins}m · ${formatINR(r.delivery_fee)}</td>
        <td>
          <span class="badge ${r.is_open ? "badge-open" : "badge-closed"}">${r.is_open ? "Open" : "Closed"}</span>
          ${r.featured ? `<span class="badge badge-featured" style="margin-left:4px">Featured</span>` : ""}
        </td>
        <td>
          <div class="table-actions">
            <button type="button" class="btn btn-outline btn-sm" data-edit-rest="${escapeHtml(r.restaurant_id)}">Edit</button>
            <button type="button" class="btn btn-danger btn-sm" data-del-rest="${escapeHtml(r.restaurant_id)}">Delete</button>
          </div>
        </td>
      </tr>`
      )
      .join("");

    body.querySelectorAll("[data-edit-rest]").forEach((btn) =>
      btn.addEventListener("click", () => {
        const rest = state.adminRestaurants.find((r) => r.restaurant_id === btn.dataset.editRest);
        if (rest) openRestaurantModal(rest);
      })
    );
    body.querySelectorAll("[data-del-rest]").forEach((btn) =>
      btn.addEventListener("click", async () => {
        if (!window.confirm("Delete this restaurant and ALL its menu items?")) return;
        try {
          const res = await api(`/api/restaurants/${encodeURIComponent(btn.dataset.delRest)}`, { method: "DELETE" });
          showToast(res.message, "success");
          await refreshAllAdminData();
        } catch (err) {
          showToast(err.message, "error");
        }
      })
    );
  }

  function renderAdminMenuTable() {
    const body = document.getElementById("adminMenuBody");
    if (!body) return;
    const filterRest = document.getElementById("adminMenuRestFilter")?.value || "";
    const rows = filterRest ? state.adminMenu.filter((m) => m.restaurant_id === filterRest) : state.adminMenu;

    if (!rows.length) {
      body.innerHTML = `<tr><td colspan="6" style="text-align:center;color:var(--ink-muted);padding:32px">No dishes found.</td></tr>`;
      return;
    }

    body.innerHTML = rows
      .map(
        (m) => `
      <tr>
        <td><strong>${escapeHtml(m.name)}</strong><div class="notif-time">${m.calories || 0} kcal · ${escapeHtml(m.spice_level || "None")}</div></td>
        <td>${escapeHtml(m.restaurant_name)}</td>
        <td>${escapeHtml(m.category)}</td>
        <td><strong>${formatINR(m.price)}</strong></td>
        <td>
          <span class="diet-dot ${m.is_veg ? "" : "non-veg"}" style="vertical-align:middle;margin-right:6px"></span>
          ${m.is_bestseller ? `<span class="badge" style="background:var(--accent-soft);color:var(--accent)">Bestseller</span>` : ""}
          ${!m.is_available ? `<span class="badge badge-closed">Sold Out</span>` : ""}
        </td>
        <td>
          <div class="table-actions">
            <button type="button" class="btn btn-outline btn-sm" data-edit-menu="${escapeHtml(m.restaurant_id)}::${escapeHtml(m.item_id)}">Edit</button>
            <button type="button" class="btn btn-danger btn-sm" data-del-menu="${escapeHtml(m.restaurant_id)}::${escapeHtml(m.item_id)}">Delete</button>
          </div>
        </td>
      </tr>`
      )
      .join("");

    body.querySelectorAll("[data-edit-menu]").forEach((btn) =>
      btn.addEventListener("click", () => {
        const [rid, iid] = btn.dataset.editMenu.split("::");
        const item = state.adminMenu.find((m) => m.restaurant_id === rid && m.item_id === iid);
        if (item) openMenuModal(item);
      })
    );
    body.querySelectorAll("[data-del-menu]").forEach((btn) =>
      btn.addEventListener("click", async () => {
        const [rid, iid] = btn.dataset.delMenu.split("::");
        if (!window.confirm("Delete this menu item?")) return;
        try {
          const res = await api(`/api/restaurants/${encodeURIComponent(rid)}/menu/${encodeURIComponent(iid)}`, {
            method: "DELETE",
          });
          showToast(res.message, "success");
          await refreshAllAdminData();
        } catch (err) {
          showToast(err.message, "error");
        }
      })
    );
  }

  function openRestaurantModal(rest = null) {
    document.getElementById("restModalTitle").textContent = rest ? "Edit Restaurant" : "Add Restaurant";
    document.getElementById("restEditId").value = rest?.restaurant_id || "";
    document.getElementById("restName").value = rest?.name || "";
    document.getElementById("restCuisine").value = rest?.cuisine || "";
    document.getElementById("restTagline").value = rest?.tagline || "";
    document.getElementById("restDescription").value = rest?.description || "";
    document.getElementById("restRating").value = rest?.rating ?? 4.6;
    document.getElementById("restEta").value = rest?.delivery_time_mins ?? 25;
    document.getElementById("restFee").value = rest?.delivery_fee ?? 29;
    document.getElementById("restMinOrder").value = rest?.min_order ?? 199;
    document.getElementById("restTier").value = rest?.price_tier || "₹₹";
    document.getElementById("restAddress").value = rest?.address || "";
    document.getElementById("restTags").value = (rest?.tags || []).join(", ");
    document.getElementById("restImageUrl").value = rest?.image_url || "";
    document.getElementById("restIsOpen").checked = rest ? Boolean(rest.is_open) : true;
    document.getElementById("restFeatured").checked = rest ? Boolean(rest.featured) : false;
    openModal("restaurantModal");
  }

  async function handleSaveRestaurant(e) {
    e.preventDefault();
    const editId = document.getElementById("restEditId").value;
    const payload = {
      name: document.getElementById("restName").value.trim(),
      cuisine: document.getElementById("restCuisine").value.trim(),
      tagline: document.getElementById("restTagline").value.trim(),
      description: document.getElementById("restDescription").value.trim(),
      rating: Number(document.getElementById("restRating").value),
      delivery_time_mins: Number(document.getElementById("restEta").value),
      delivery_fee: Number(document.getElementById("restFee").value),
      min_order: Number(document.getElementById("restMinOrder").value),
      price_tier: document.getElementById("restTier").value,
      address: document.getElementById("restAddress").value.trim(),
      tags: document.getElementById("restTags").value,
      image_url: document.getElementById("restImageUrl").value.trim(),
      is_open: document.getElementById("restIsOpen").checked,
      featured: document.getElementById("restFeatured").checked,
    };

    try {
      const res = editId
        ? await api(`/api/restaurants/${encodeURIComponent(editId)}`, { method: "PUT", body: payload })
        : await api("/api/restaurants", { method: "POST", body: payload });
      closeModal("restaurantModal");
      showToast(res.message, "success");
      await refreshAllAdminData();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function openMenuModal(item = null) {
    const restSelect = document.getElementById("menuRestSelect");
    restSelect.innerHTML = state.adminRestaurants
      .map((r) => `<option value="${escapeHtml(r.restaurant_id)}">${escapeHtml(r.name)}</option>`)
      .join("");
    restSelect.disabled = Boolean(item);
    document.getElementById("menuModalTitle").textContent = item ? "Edit Menu Item" : "Add Menu Item";
    document.getElementById("menuEditItemId").value = item?.item_id || "";
    document.getElementById("menuEditRestId").value = item?.restaurant_id || "";
    if (item) restSelect.value = item.restaurant_id;
    document.getElementById("menuName").value = item?.name || "";
    document.getElementById("menuCategory").value = item?.category || "";
    document.getElementById("menuDescription").value = item?.description || "";
    document.getElementById("menuPrice").value = item?.price ?? "";
    document.getElementById("menuSpice").value = item?.spice_level || "None";
    document.getElementById("menuCalories").value = item?.calories ?? 420;
    document.getElementById("menuPrep").value = item?.prep_time_mins ?? 15;
    document.getElementById("menuIsVeg").checked = item ? Boolean(item.is_veg) : true;
    document.getElementById("menuBestseller").checked = item ? Boolean(item.is_bestseller) : false;
    document.getElementById("menuAvailable").checked = item ? Boolean(item.is_available) : true;
    openModal("menuModal");
  }

  async function handleSaveMenuItem(e) {
    e.preventDefault();
    const editItemId = document.getElementById("menuEditItemId").value;
    const rid = document.getElementById("menuEditRestId").value || document.getElementById("menuRestSelect").value;
    const payload = {
      name: document.getElementById("menuName").value.trim(),
      category: document.getElementById("menuCategory").value.trim(),
      description: document.getElementById("menuDescription").value.trim(),
      price: Number(document.getElementById("menuPrice").value),
      spice_level: document.getElementById("menuSpice").value,
      calories: Number(document.getElementById("menuCalories").value),
      prep_time_mins: Number(document.getElementById("menuPrep").value),
      is_veg: document.getElementById("menuIsVeg").checked,
      is_bestseller: document.getElementById("menuBestseller").checked,
      is_available: document.getElementById("menuAvailable").checked,
    };

    try {
      const res = editItemId
        ? await api(`/api/restaurants/${encodeURIComponent(rid)}/menu/${encodeURIComponent(editItemId)}`, {
            method: "PUT",
            body: payload,
          })
        : await api(`/api/restaurants/${encodeURIComponent(rid)}/menu`, { method: "POST", body: payload });
      closeModal("menuModal");
      showToast(res.message, "success");
      await refreshAllAdminData();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function loadAdminDiagnostics() {
    try {
      const [health, notifRes] = await Promise.all([api("/api/health"), api("/api/notifications?limit=15")]);
      const diag = document.getElementById("diagDetails");
      if (diag) {
        diag.innerHTML = `
          <div class="kv-row"><span>Execution Mode</span><strong>${escapeHtml(health.mode_label)} (${escapeHtml(health.mode)})</strong></div>
          <div class="kv-row"><span>AWS Region</span><strong>${escapeHtml(health.aws_region)}</strong></div>
          <div class="kv-row"><span>Authentication</span><strong>${escapeHtml(health.auth_method)}</strong></div>
          <div class="kv-row"><span>Status Reason</span><strong>${escapeHtml(health.aws_reason)}</strong></div>
          <div class="kv-row"><span>Restaurants Table</span><strong>${escapeHtml(health.tables.restaurants)}</strong></div>
          <div class="kv-row"><span>Menu Table</span><strong>${escapeHtml(health.tables.menu)}</strong></div>
          <div class="kv-row"><span>Orders Table</span><strong>${escapeHtml(health.tables.orders)}</strong></div>
          <div class="kv-row"><span>Amazon SNS</span><strong>${escapeHtml(health.sns.status_message)}</strong></div>
          <div class="kv-row"><span>EC2 Ready</span><strong>${health.ec2_ready ? "Yes (Gunicorn compatible)" : "No"}</strong></div>
        `;
      }
      const resetWrap = document.getElementById("demoResetWrap");
      if (resetWrap) resetWrap.style.display = health.mode === "LOCAL_DEMO" ? "block" : "none";

      const list = document.getElementById("adminNotifList");
      if (list) list.innerHTML = renderNotificationsMarkup(notifRes.notifications || []);
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function handleTestSns(e) {
    e.preventDefault();
    try {
      const res = await api("/api/notifications/test", {
        method: "POST",
        body: {
          subject: document.getElementById("snsSubject").value.trim(),
          message: document.getElementById("snsMessage").value.trim(),
        },
      });
      showToast(res.message, "success");
      await refreshAllAdminData();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function handleResetDemo() {
    if (!window.confirm("Reset local demo data back to the original seeded state?")) return;
    try {
      const res = await api("/api/demo/reset", { method: "POST" });
      showToast(res.message, "success");
      await refreshAllAdminData();
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  // ------------------------------------------------------------------------
  // Bootstrap
  // ------------------------------------------------------------------------
  document.addEventListener("DOMContentLoaded", () => {
    bindGlobalUI();
    if (state.page === "home") initHomePage();
    else if (state.page === "restaurant") initRestaurantPage();
    else if (state.page === "orders") initOrdersPage();
    else if (state.page === "admin") initAdminPage();
  });
})();
