(() => {
  const page = document.body.dataset.authPage;
  const $ = (selector, root = document) => root.querySelector(selector);
  let ownerCsrfToken = '';
  let platformCsrfToken = '';

  async function request(path, options = {}) {
    const headers = new Headers(options.headers || {});
    const method = (options.method || 'GET').toUpperCase();
    const platformRequest = path.startsWith('/api/platform/');
    const token = platformRequest ? platformCsrfToken : ownerCsrfToken;
    if (!['GET', 'HEAD', 'OPTIONS'].includes(method) && token) headers.set('X-CSRF-Token', token);
    if (options.body && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json');
    const response = await fetch(path, { ...options, method, headers, credentials: 'same-origin', cache: 'no-store' });
    const payload = await response.json().catch(() => null);
    if (!response.ok) {
      const error = new Error(payload?.detail || 'The request could not be completed.');
      error.status = response.status;
      throw error;
    }
    return payload;
  }

  function showMessage(element, text, type = 'error') {
    element.textContent = text;
    element.className = `auth-message${type === 'error' ? '' : ` ${type}`}`;
    element.hidden = false;
  }

  function setBusy(form, busy) {
    const button = form.querySelector('button[type="submit"]');
    button.disabled = busy;
  }

  async function initializeOwnerSignIn() {
    try {
      await request('/api/session');
      window.location.replace('/');
      return;
    } catch (error) {
      if (error.status !== 401) {
        showMessage($('#owner-sign-in-message'), error.message);
        return;
      }
    }
    try {
      const status = await request('/api/setup-status');
      if (status.setup_required) window.location.replace('/owner/setup');
    } catch (error) {
      showMessage($('#owner-sign-in-message'), error.message);
    }
  }

  async function initializeOwnerSetup() {
    const form = $('#owner-setup-form');
    const statusMessage = $('#owner-setup-status');
    const contact = $('#owner-setup-contact');
    try {
      const status = await request('/api/setup-status');
      if (status.setup_required) {
        statusMessage.hidden = true;
        contact.hidden = true;
        form.hidden = false;
        return;
      }
      contact.hidden = false;
      showMessage(statusMessage, 'First-time setup is not available for this request. Sign in if your account exists, or ask your platform administrator for help.', 'info');
    } catch (error) {
      contact.hidden = false;
      showMessage(statusMessage, error.message);
    }
  }

  async function initializePlatformSignIn() {
    try {
      await request('/api/platform/session');
      window.location.replace('/');
      return;
    } catch (error) {
      if (error.status !== 401) {
        showMessage($('#platform-sign-in-message'), error.message);
        return;
      }
    }
    if (new URLSearchParams(window.location.search).has('reset')) {
      showMessage($('#platform-sign-in-message'), 'Password reset. Sign in with your new password.', 'success');
    }
  }

  async function initializePlatformChangePassword() {
    const form = $('#platform-change-password-form');
    const status = $('#platform-change-password-status');
    try {
      const session = await request('/api/platform/session');
      platformCsrfToken = session.csrf_token;
      status.hidden = true;
      form.hidden = false;
    } catch (error) {
      if (error.status === 401) {
        window.location.replace('/platform/sign-in');
        return;
      }
      showMessage(status, error.message);
    }
  }

  async function submitOwnerSignIn(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const message = $('#owner-sign-in-message');
    message.hidden = true;
    setBusy(form, true);
    try {
      const payload = await request('/api/session', {
        method: 'POST',
        body: JSON.stringify({
          username: $('#owner-username').value.trim(),
          password: $('#owner-password').value,
        }),
      });
      ownerCsrfToken = payload.csrf_token;
      window.location.assign('/');
    } catch (error) {
      showMessage(message, error.message);
    } finally {
      setBusy(form, false);
    }
  }

  async function submitOwnerSetup(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const message = $('#owner-setup-message');
    message.hidden = true;
    const password = $('#setup-password').value;
    if (password !== $('#setup-confirm-password').value) {
      showMessage(message, 'The passwords do not match.');
      return;
    }
    setBusy(form, true);
    try {
      const payload = await request('/api/setup-admin', {
        method: 'POST',
        body: JSON.stringify({ username: $('#setup-username').value.trim(), password }),
      });
      ownerCsrfToken = payload.csrf_token;
      window.location.assign('/');
    } catch (error) {
      showMessage(message, error.message);
    } finally {
      setBusy(form, false);
    }
  }

  async function submitPlatformSignIn(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const message = $('#platform-sign-in-message');
    message.hidden = true;
    setBusy(form, true);
    try {
      const payload = await request('/api/platform/session', {
        method: 'POST',
        body: JSON.stringify({
          username: $('#platform-username').value.trim(),
          password: $('#platform-password').value,
        }),
      });
      platformCsrfToken = payload.csrf_token;
      window.location.assign('/');
    } catch (error) {
      showMessage(message, error.message);
    } finally {
      setBusy(form, false);
    }
  }

  async function submitForgotPassword(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const message = $('#platform-forgot-password-message');
    message.hidden = true;
    setBusy(form, true);
    const identity = $('#reset-identity').value.trim();
    try {
      await request('/api/platform/password/forgot', {
        method: 'POST',
        body: JSON.stringify({ username: identity }),
      });
      window.location.assign('/platform/reset-password');
    } catch (error) {
      showMessage(message, error.message);
    } finally {
      setBusy(form, false);
    }
  }

  async function submitPasswordReset(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const message = $('#platform-reset-password-message');
    message.hidden = true;
    const password = $('#reset-password').value;
    if (password !== $('#reset-confirm-password').value) {
      showMessage(message, 'The passwords do not match.');
      return;
    }
    setBusy(form, true);
    try {
      await request('/api/platform/password/reset', {
        method: 'POST',
        body: JSON.stringify({
          username: $('#reset-identity').value.trim(),
          code: $('#reset-code').value,
          password,
        }),
      });
      window.location.assign('/platform/sign-in?reset=1');
    } catch (error) {
      showMessage(message, error.message);
    } finally {
      setBusy(form, false);
    }
  }

  async function submitPasswordChange(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const message = $('#platform-change-password-message');
    message.hidden = true;
    const password = $('#new-password').value;
    if (password !== $('#confirm-new-password').value) {
      showMessage(message, 'The passwords do not match.');
      return;
    }
    setBusy(form, true);
    try {
      await request('/api/platform/session/password', {
        method: 'POST',
        body: JSON.stringify({
          current_password: $('#current-password').value,
          password,
        }),
      });
      showMessage(message, 'Password updated. Other Employer sessions have been signed out.', 'success');
      form.reset();
    } catch (error) {
      showMessage(message, error.message);
    } finally {
      setBusy(form, false);
    }
  }

  const handlers = {
    'owner-sign-in': {
      initialize: initializeOwnerSignIn,
      form: '#owner-sign-in-form',
      submit: submitOwnerSignIn,
    },
    'owner-setup': {
      initialize: initializeOwnerSetup,
      form: '#owner-setup-form',
      submit: submitOwnerSetup,
    },
    'platform-sign-in': {
      initialize: initializePlatformSignIn,
      form: '#platform-sign-in-form',
      submit: submitPlatformSignIn,
    },
    'platform-forgot-password': {
      form: '#platform-forgot-password-form',
      submit: submitForgotPassword,
    },
    'platform-reset-password': {
      form: '#platform-reset-password-form',
      submit: submitPasswordReset,
    },
    'platform-change-password': {
      initialize: initializePlatformChangePassword,
      form: '#platform-change-password-form',
      submit: submitPasswordChange,
    },
  };
  const handler = handlers[page];
  if (!handler) return;
  if (handler.form) $(handler.form).addEventListener('submit', handler.submit);
  if (handler.initialize) handler.initialize();
})();
