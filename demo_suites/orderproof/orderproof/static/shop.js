"use strict";

const states = {
  PENDING: "待支付", PAID: "已支付", CANCELLED: "已取消", REFUNDED: "已退款", EXPIRED: "已过期",
};
const errors = {
  ORDER_EXPIRED: "已超过 15 分钟支付期限，库存和优惠券已释放。",
  NO_STOCK: "库存不足，请调整购买数量。",
  COUPON_BUSY: "优惠券已被占用，请重新确认金额。",
  INVALID_STATE: "这笔订单的状态已改变，请核对订单记录。",
  STORAGE_FAILURE: "暂时无法保存，请稍后重试。",
  KEY_CONFLICT: "下单信息有变化，请核对订单记录。",
};
let store;
let busy = false;
let pendingSubmit = null;
// POST 已确认，直到读回新快照之前，只允许重试 GET。
let confirmed = null;

function renderOrders() {
  const list = byId("orders");
  list.replaceChildren();
  if (!store.orders.length) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "还没有订单。提交后可在这里模拟支付、取消或退款。";
    list.append(empty);
    return;
  }
  for (const order of store.orders) {
    const item = byId("order").content.firstElementChild.cloneNode(true);
    item.id = "order-" + order.id;
    item.dataset.state = order.state;
    item.querySelector(".number").textContent = "订单 #" + String(order.id).padStart(4, "0");
    item.querySelector("[data-testid=state]").textContent = states[order.state];
    item.querySelector(".sub").textContent = order.items.map(line =>
      names[line.sku] + " × " + line.quantity).join("、")
      + (order.coupon ? "　·　用券减 " + money(order.discount) : "　·　未用券");
    item.querySelector(".amount").textContent = money(order.total);
    function action(name, style, onClick) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = name;
      btn.className = style;
      btn.onclick = onClick;
      item.querySelector(".actions").append(btn);
    }
    if (order.state === "PENDING") {
      item.querySelector(".deadline").textContent = "请在 "
        + new Date(order.expires_at * 1000).toLocaleTimeString("zh-CN", {hour12: false}) + " 前支付";
      action("取消订单", "", () => confirmClose(order, false));
      if (store.worker_active) {
        action("延时支付", "", () => execute(order, "callbacks", {
          payment_id: "demo-" + order.id, amount: order.total,
          event_id: "event-" + order.id, kind: "SUCCESS", delay: 2,
        }));
      }
      action("模拟支付", "primary", () => execute(order, "pay", {
        payment_id: "demo-" + order.id, amount: order.total,
      }));
    } else if (order.state === "PAID") {
      action("申请退款", "", () => confirmClose(order, true));
    }
    list.append(item);
  }
}

function confirmClose(order, refund) {
  const dialog = byId("dialog");
  byId("confirmTitle").textContent = refund ? "申请全额退款？" : "取消这笔订单？";
  byId("confirmCopy").textContent = "订单 #" + order.id + " · "
    + (refund ? "模拟退回 " + money(order.total) + "，" : "")
    + "将释放 " + order.quantity + " 件库存" + (order.coupon ? "及优惠券。" : "。");
  byId("confirm").textContent = refund ? "确认退款" : "确认取消";
  dialog.returnValue = "";
  dialog.onclose = () => {
    if (dialog.returnValue === "confirm") execute(order, refund ? "refund" : "cancel");
  };
  dialog.showModal();
}

function execute(order, action, body = {}) {
  refresh("/orders/" + order.id + "/" + action, body);
}

// 页面只轮询回执。入账由服务端完成，切换访客后不再展示原账户的消息。
async function watchReceipt(eventId, account) {
  for (let attempt = 0; attempt < 24; attempt++) {
    await new Promise(resolve => setTimeout(resolve, 350));
    if (visitor.name !== account || confirmed || pendingSubmit) return;
    try {
      const result = await visitor.request("/callbacks/" + eventId);
      const event = await result.json();
      if (event.result && event.result !== "QUEUED" && !busy && visitor.name === account) {
        await refresh();
        if (event.result === "AUTO_REFUND") {
          byId("message").textContent = "支付通知晚于订单关闭，款项已模拟原路退回。";
        }
        return;
      }
    } catch {
      break;
    }
  }
  if (visitor.name === account) byId("message").textContent = "暂未读到回执，请刷新库存核对订单。";
}

async function refresh(path, body, key) {
  if (busy || (confirmed && path)) return;
  busy = true;
  const main = document.querySelector("main");
  main.inert = true;
  byId("guest").disabled = true;
  const message = byId("message");
  message.textContent = "";
  let changedOrder;
  try {
    if (path) {
      const headers = {"Content-Type": "application/json"};
      if (key) headers["Idempotency-Key"] = key;
      const response = await visitor.request(path, {
        method: "POST", headers, body: JSON.stringify(body),
      });
      const result = await response.json();
      changedOrder = result.id ?? result.order_id;
      const queued = Boolean(result.event_id);
      if (queued) {
        message.textContent = "等待支付通知，预计 2 秒后更新。";
        watchReceipt(result.event_id, visitor.name);
      }
      if (response.ok) {
        confirmed = {
          id: changedOrder,
          label: queued ? "已提交支付" : (path === "/orders" ? "已创建" : states[result.state]),
        };
      }
      if (key && response.status < 500) pendingSubmit = null;
      if (!response.ok) {
        message.textContent = errors[result.error] || "提交失败，请核对订单。";
      }
    }
    const headers = pendingSubmit ? {"Idempotency-Key": pendingSubmit.key} : {};
    const response = await visitor.request("/store", {headers});
    if (!response.ok) throw new Error();
    store = await response.json();
    if (store.confirmed_id) {
      message.textContent = "订单 #" + String(store.confirmed_id).padStart(4, "0") + " 已确认，无需重复下单。";
      pendingSubmit = null;
    }
    cart.update(store);
    byId("guest").disabled = false;
    renderOrders();
    changedOrder = confirmed?.id ?? changedOrder;
    confirmed = null;
    if (path || changedOrder) {
      const destination = message.textContent ? message : byId("order-" + changedOrder);
      destination.scrollIntoView({block: "nearest"});
    }
  } catch {
    if (confirmed) {
      document.querySelectorAll("main button:not(#refresh), main input, main select")
        .forEach(control => { control.disabled = true; });
      message.textContent = "订单 #" + String(confirmed.id).padStart(4, "0") + " "
        + confirmed.label + "。库存刷新失败，请点击「刷新库存」，无需再次提交。";
    } else {
      byId("guest").disabled = false;
      message.textContent = pendingSubmit
        ? "连接中断，提交结果未知。保持选择不变，重试将沿用原请求编号。"
        : "连接中断，请刷新库存并核对订单后再操作。";
    }
    message.scrollIntoView({block: "nearest"});
  } finally {
    main.inert = false;
    busy = false;
  }
}

byId("guest").value = visitor.name;
byId("guest").onchange = event => {
  visitor.choose(event.target.value);
  byId("orders").replaceChildren();
  cart.reset();
  pendingSubmit = null;
  store = null;
  document.querySelectorAll("main button:not(#refresh), main input")
    .forEach(control => { control.disabled = true; });
  refresh();
};
byId("refresh").onclick = () => refresh();
byId("submit").onclick = () => {
  const body = cart.request();
  const signature = JSON.stringify(body);
  // 同一页面里响应丢失后，原样重试沿用同一个幂等键。
  if (pendingSubmit?.signature !== signature) {
    pendingSubmit = {signature, key: crypto.randomUUID()};
  }
  refresh("/orders", body, pendingSubmit.key);
};
refresh();
