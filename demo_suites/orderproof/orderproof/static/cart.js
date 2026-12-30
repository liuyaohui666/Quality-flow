"use strict";

const byId = id => document.getElementById(id);
const money = cents => "¥" + (cents / 100).toFixed(2);
const names = {BOOK: "手账本", PEN: "中性笔", TAPE: "和纸胶带"};
const prefixes = {BOOK: "", PEN: "pen-", TAPE: "tape-"};

const cart = {
  counts: {BOOK: 2, PEN: 0, TAPE: 0},
  wantsCoupon: true,

  reset() {
    this.counts = {BOOK: 2, PEN: 0, TAPE: 0};
    this.wantsCoupon = true;
  },

  request() {
    const items = Object.entries(this.counts).filter(([, n]) => n)
      .map(([sku, quantity]) => ({sku, quantity}));
    return {items, coupon: byId("coupon").checked ? this.data.coupon.code : null};
  },

  update(data = this.data) {
    this.data = data;
    const {products, coupon} = data;
    const lines = byId("lines");
    lines.replaceChildren();
    let subtotal = 0;
    const stock = Object.fromEntries(products.map(p => [p.sku, p.stock]));
    for (const product of products) {
      const {sku, price} = product;
      const prefix = prefixes[sku];
      const minimum = sku === "BOOK" && !this.counts.PEN && !this.counts.TAPE ? 1 : 0;
      const qty = Math.min(stock[sku], Math.max(minimum, this.counts[sku]));
      this.counts[sku] = qty;
      byId(prefix + "quantity").textContent = qty;
      byId(prefix + "minus").disabled = qty <= minimum;
      byId(prefix + "plus").disabled = qty >= stock[sku];
      if (sku === "BOOK") {
        byId("price").textContent = money(price);
        byId("stock").textContent = stock.BOOK;
      } else {
        byId(prefix + "stock").textContent = money(price) + " · 库存 " + stock[sku];
      }
      subtotal += qty * price;
      const row = document.createElement("div");
      const label = document.createElement("span");
      const value = document.createElement("span");
      label.textContent = names[sku] + " × " + qty;
      value.textContent = money(qty * price);
      if (!qty) row.classList.add("not-selected");
      row.append(label, value);
      lines.append(row);
    }
    const canUse = coupon.available && subtotal >= coupon.minimum;
    const checked = canUse && this.wantsCoupon;
    const discount = checked ? coupon.discount : 0;
    byId("coupon").disabled = !canUse;
    byId("coupon").checked = checked;
    byId("couponTitle").textContent =
      "满 " + money(coupon.minimum) + " 减 " + money(coupon.discount);
    let couponHint = checked ? "已选择" : "可使用";
    if (!coupon.available) couponHint = "已被占用";
    else if (!canUse) couponHint = "还差 " + money(coupon.minimum - subtotal);
    byId("couponInfo").textContent = coupon.code + " · " + couponHint;
    byId("subtotal").textContent = money(subtotal);
    byId("discount").textContent = discount ? "−" + money(discount) : money(0);
    byId("total").textContent = money(subtotal - discount);
    byId("submit").disabled = subtotal === 0;
    byId("hint").textContent = subtotal
      ? "下单后保留库存 15 分钟，支付仅作模拟"
      : "请添加有库存的商品，或取消待支付订单释放库存";
  },
};

for (const [sku, prefix] of Object.entries(prefixes)) {
  byId(prefix + "plus").onclick = () => { cart.counts[sku]++; cart.update(); };
  byId(prefix + "minus").onclick = () => { cart.counts[sku]--; cart.update(); };
}
byId("coupon").onchange = event => { cart.wantsCoupon = event.target.checked; cart.update(); };
