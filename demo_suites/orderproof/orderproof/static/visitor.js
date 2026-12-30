"use strict";

// 同一浏览器的两个演示身份分别持有服务端发放的随机令牌。
const visitor = {
  name: sessionStorage.getItem("paperday.active") ?? "lin",

  choose(name) {
    this.name = name;
    sessionStorage.setItem("paperday.active", name);
  },

  async request(path, options = {}) {
    const key = "paperday:" + this.name;
    let token = localStorage.getItem(key);
    if (!token) {
      const session = await fetch("/api/sessions", {
        method: "POST", headers: {"Content-Type": "application/json"}, body: "{}",
      });
      if (!session.ok) throw new Error("访客初始化失败");
      token = (await session.json()).token;
      localStorage.setItem(key, token);
    }
    const headers = {...options.headers, Authorization: "Bearer " + token};
    const result = await fetch("/api" + path, {...options, headers, cache: "no-store"});
    // 同一端口换了一份新的演示数据库时，只允许读操作重新获取访客身份。
    if (result.status === 401 && path === "/store" && !options.retried) {
      localStorage.removeItem(key);
      return this.request(path, {...options, retried: true});
    }
    return result;
  },
};
