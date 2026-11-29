(() => {
  "use strict";

  const form = document.querySelector("#auth-form");
  const confirmPassword = document.querySelector("#auth-confirm");
  const authError = document.querySelector("#auth-error");
  const logout = document.querySelector("#logout");

  async function authRequest(path, data) {
    const response = await fetch(path, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(data),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "操作失败，请重试。");
  }

  form?.addEventListener("submit", async (event) => {
    event.preventDefault();
    authError.hidden = true;
    const data = Object.fromEntries(new FormData(form));
    if (confirmPassword && confirmPassword.value !== data.password) {
      authError.textContent = "两次输入的密码不一致。";
      authError.hidden = false;
      confirmPassword.focus();
      return;
    }
    const button = form.querySelector("button[type=submit]");
    button.disabled = true;
    try {
      await authRequest(form.action, data);
      location.replace(confirmPassword ? "/login" : "/");
    } catch (error) {
      authError.textContent = error.message;
      authError.hidden = false;
    } finally {
      button.disabled = false;
    }
  });

  logout?.addEventListener("click", async () => {
    logout.disabled = true;
    try {
      await authRequest("/api/auth/logout", {});
      location.replace("/login");
    } catch {
      window.alert("退出登录失败，请重试。");
      logout.disabled = false;
    }
  });
})();
