const loginButton = document.getElementById("login-command-button");
const loginStatus = document.getElementById("login-status");
const loginLink = document.getElementById("login-link");
const localAppOrigin = "http://localhost:5000";

function setStatus(message, state) {
  loginStatus.textContent = message;
  loginStatus.dataset.state = state || "";
}

function setBusy(busy) {
  loginButton.disabled = busy;
  loginButton.setAttribute("aria-busy", String(busy));
}

async function postJson(path, data) {
  if (window.location.origin !== localAppOrigin) {
    throw new Error(
      "Open the local app at http://localhost:5000/ (not Live Server)."
    );
  }

  const response = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
  const responseText = await response.text();
  let result;
  try {
    result = JSON.parse(responseText);
  } catch {
    throw new Error(
      `The local app returned an unexpected response (HTTP ${response.status}). ` +
        "Open http://localhost:5000/ and try again."
    );
  }
  if (!response.ok) {
    throw new Error(result.error || "The local login request failed.");
  }
  return result;
}

loginButton.addEventListener("click", async function () {
  const loginWindow = window.open("about:blank", "_blank");
  if (loginWindow) {
    loginWindow.opener = null;
  }
  setBusy(true);
  setStatus("Connecting to the local Python app...");
  loginLink.hidden = true;

  try {
    const result = await postJson("/api/login", {});
    loginLink.href = result.login_url;
    loginLink.hidden = false;
    setStatus(
      "Sign in to FYERS. Login will complete automatically when it redirects here."
    );
    if (loginWindow) {
      loginWindow.location.href = result.login_url;
    }
  } catch (error) {
    if (loginWindow) {
      loginWindow.close();
    }
    setStatus(
      error instanceof Error
        ? error.message
        : "Could not connect to the local Python app.",
      "error"
    );
  } finally {
    setBusy(false);
  }
});

const callbackParams = new URLSearchParams(window.location.search);
if (callbackParams.has("auth_code")) {
  const callbackUrl = window.location.href;
  window.history.replaceState(null, document.title, window.location.pathname);
  setBusy(true);
  setStatus("Completing FYERS login...");
  postJson("/api/complete", { redirected_url: callbackUrl })
    .then(function (result) {
      setStatus(result.message, "success");
      window.location.assign("/dashboard");
    })
    .catch(function (error) {
      setStatus(
        error instanceof Error ? error.message : "Could not complete login.",
        "error"
      );
    })
    .finally(function () {
      setBusy(false);
    });
}
