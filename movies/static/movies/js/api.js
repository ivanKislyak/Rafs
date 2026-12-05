class APIError extends Error {
  constructor(status, data) {
    super(`HTTP ${status}`);
    this.name = "APIError";
    this.status = status;
    this.data = data;
  }
}

function getCookie(field) {
  return document.cookie
    .split("; ")
    .find((row) => row.startsWith(field + "="))
    ?.split("=")[1];
}

// Text of a 429 answer ("Too many requests. Please try again in 3 minutes."), or null for other errors.
function throttledMessage(error) {
  const detail = error instanceof APIError && error.status === 429 ? error.data?.detail : null;
  return typeof detail === "string" ? detail : null;
}

async function apiRequest(url, { method = "GET", body = null } = {}) {
  // FormData (file upload) goes as is: the browser sets Content-Type with the boundary itself.
  const isFormData = body instanceof FormData;
  const headers = isFormData ? {} : { "Content-Type": "application/json" };
  if (["POST", "PUT", "PATCH", "DELETE"].includes(method.toUpperCase())) {
    headers["X-CSRFToken"] = getCookie("csrftoken");
  }
  const options = {
    method: method,
    credentials: "same-origin",
    headers: headers,
    body: isFormData || body === null ? body : JSON.stringify(body),
  };
  const response = await fetch(url, options);

  if (!response.ok) {
    const data = (await response.text()).trim();
    let dataJSON = null;
    try {
      dataJSON = JSON.parse(data);
    } catch (error) {}
    throw new APIError(response.status, dataJSON);
  }

  if (response.status === 204) {
    return { status: response.status, data: null };
  }
  const results = await response.json();
  return { status: response.status, data: results };
}
