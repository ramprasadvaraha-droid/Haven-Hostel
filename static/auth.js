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
    const response = await fetch(path, { ...options, method, headers, credentials: 'include', cache: 'no-store' });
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
    const password = $('#owner-password');
    const passwordToggle = $('#toggle-owner-password');
    passwordToggle.addEventListener('click', () => {
      const visible = password.type === 'password';
      password.type = visible ? 'text' : 'password';
      passwordToggle.setAttribute('aria-pressed', String(visible));
      passwordToggle.setAttribute('aria-label', visible ? 'Hide password' : 'Show password');
      passwordToggle.title = visible ? 'Hide password' : 'Show password';
    });
    try {
      const session = await request('/api/session');
      if (session.user.onboarding_required) {
        $('#owner-sign-in-message').hidden = true;
      }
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
    if (new URLSearchParams(window.location.search).has('reset')) {
      showMessage($('#owner-sign-in-message'), 'Password reset. Sign in with your new password.', 'success');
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
      window.location.assign(payload.user.onboarding_required ? '/owner/verify-email' : '/owner/app');
    } catch (error) {
      showMessage(message, error.status === 401 ? 'Incorrect username or password.' : error.message);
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
      window.location.assign('/owner/app');
    } catch (error) {
      showMessage(message, error.message);
    } finally {
      setBusy(form, false);
    }
  }

  function initializeOwnerSignup() {
    const email = sessionStorage.getItem('owner-signup-email');
    $('#owner-signup-resend').addEventListener('click', resendOwnerSignupCode);
    if (email) {
      $('#signup-email').value = email;
      $('#owner-signup-form').hidden = true;
      $('#owner-signup-confirm-form').hidden = false;
      showMessage($('#owner-signup-status'), `Enter the verification code sent to ${email}.`, 'success');
    }
  }

  async function submitOwnerSignup(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const message = $('#owner-signup-message');
    message.hidden = true;
    if ($('#signup-password').value !== $('#signup-confirm-password').value) {
      showMessage(message, 'The passwords do not match.');
      return;
    }

    setBusy(form, true);
    try {
      const payload = await request('/api/owner/sign-up', {
        method: 'POST',
        body: JSON.stringify({
          owner_name: $('#signup-owner-name').value.trim(),
          hostel_name: $('#signup-hostel-name').value.trim(),
          hostel_address: $('#signup-hostel-address').value.trim(),
          location: $('#signup-location').value.trim(),
          mobile: $('#signup-mobile').value.trim(),
          email: $('#signup-email').value.trim(),
          password: $('#signup-password').value,
          referral_code: $('#signup-referral-code').value.trim() || null,
        }),
      });
      const email = $('#signup-email').value.trim().toLowerCase();
      sessionStorage.setItem('owner-signup-email', email);
      $('#signup-password').value = '';
      $('#signup-confirm-password').value = '';
      $('#owner-signup-form').hidden = true;
      $('#owner-signup-confirm-form').hidden = false;
      showMessage($('#owner-signup-status'), payload.message, 'success');
      $('#signup-code').focus();
    } catch (error) {
      showMessage(message, error.message);
    } finally {
      setBusy(form, false);
    }
  }

  async function submitOwnerSignupCode(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const message = $('#owner-signup-confirm-message');
    const email = sessionStorage.getItem('owner-signup-email') || $('#signup-email').value.trim();
    message.hidden = true;
    setBusy(form, true);
    try {
      const payload = await request('/api/owner/sign-up/confirm', {
        method: 'POST',
        body: JSON.stringify({ email, code: $('#signup-code').value.trim() }),
      });
      ownerCsrfToken = payload.csrf_token;
      sessionStorage.removeItem('owner-signup-email');
      window.location.assign('/owner/app');
    } catch (error) {
      showMessage(message, error.message);
    } finally {
      setBusy(form, false);
    }
  }

  async function resendOwnerSignupCode() {
    const button = $('#owner-signup-resend');
    const email = sessionStorage.getItem('owner-signup-email') || $('#signup-email').value.trim();
    const message = $('#owner-signup-confirm-message');
    message.hidden = true;
    button.disabled = true;
    try {
      const payload = await request('/api/owner/sign-up/resend', {
        method: 'POST',
        body: JSON.stringify({ email }),
      });
      showMessage(message, payload.message, 'success');
    } catch (error) {
      showMessage(message, error.message);
    } finally {
      button.disabled = false;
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

  async function initializeOwnerEmailVerification() {
    try {
      const session = await request('/api/session');
      ownerCsrfToken = session.csrf_token;
      sessionStorage.setItem('owner-onboarding-username', session.user.username);
      if (!session.user.onboarding_required) {
        window.location.replace('/owner/app');
        return;
      }
      if (session.user.email_verified) {
        window.location.replace('/owner/forgot-password');
        return;
      }
      if (session.user.email) {
        $('#owner-email').value = session.user.email;
        $('#owner-email').readOnly = true;
      }
    } catch (error) {
      if (error.status === 401) {
        window.location.replace('/owner/sign-in');
        return;
      }
      showMessage($('#owner-email-request-message'), error.message);
    }
  }

  async function submitOwnerEmailVerificationRequest(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const message = $('#owner-email-request-message');
    message.hidden = true;
    setBusy(form, true);
    try {
      await request('/api/session/email/verification/request', {
        method: 'POST',
        body: JSON.stringify({ email: $('#owner-email').value.trim() }),
      });
      showMessage(message, 'Code sent. Check your email and enter the 8-digit code.', 'success');
      $('#owner-email-confirm-form').hidden = false;
      $('#owner-email-code').focus();
    } catch (error) {
      showMessage(message, error.message);
    } finally {
      setBusy(form, false);
    }
  }

  async function submitOwnerEmailVerificationConfirm(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const message = $('#owner-email-confirm-message');
    message.hidden = true;
    setBusy(form, true);
    try {
      await request('/api/session/email/verification/confirm', {
        method: 'POST',
        body: JSON.stringify({ code: $('#owner-email-code').value.trim() }),
      });
      window.location.assign('/owner/forgot-password');
    } catch (error) {
      showMessage(message, error.message);
    } finally {
      setBusy(form, false);
    }
  }

  async function initializeOwnerForgotPassword() {
    const username = sessionStorage.getItem('owner-onboarding-username');
    if (username) $('#owner-reset-username').value = username;
    try {
      const session = await request('/api/session');
      ownerCsrfToken = session.csrf_token;
      if (session.user.onboarding_required && session.user.email_verified) {
        $('#owner-reset-username').value = session.user.username;
        $('#owner-reset-username').readOnly = true;
        sessionStorage.setItem('owner-onboarding-username', session.user.username);
      }
    } catch (error) {
      if (error.status !== 401) {
        showMessage($('#owner-forgot-password-message'), error.message);
      }
    }
  }

  async function submitOwnerForgotPassword(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const message = $('#owner-forgot-password-message');
    message.hidden = true;
    setBusy(form, true);
    const username = $('#owner-reset-username').value.trim();
    try {
      await request('/api/password/forgot', {
        method: 'POST',
        body: JSON.stringify({ username }),
      });
      sessionStorage.setItem('owner-onboarding-username', username);
      window.location.assign('/owner/reset-password');
    } catch (error) {
      showMessage(message, error.message);
    } finally {
      setBusy(form, false);
    }
  }

  function initializeOwnerResetPassword() {
    const username = sessionStorage.getItem('owner-onboarding-username');
    if (username) $('#owner-reset-identity').value = username;
  }

  async function submitOwnerPasswordReset(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const message = $('#owner-reset-password-message');
    message.hidden = true;
    const password = $('#owner-new-password').value;
    if (password !== $('#owner-confirm-password').value) {
      showMessage(message, 'The passwords do not match.');
      return;
    }
    setBusy(form, true);
    try {
      await request('/api/password/reset', {
        method: 'POST',
        body: JSON.stringify({
          username: $('#owner-reset-identity').value.trim(),
          code: $('#owner-reset-code').value.trim(),
          password,
        }),
      });
      sessionStorage.removeItem('owner-onboarding-username');
      window.location.assign('/owner/sign-in?reset=1');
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
    'owner-sign-up': {
      initialize: initializeOwnerSignup,
      forms: [
        ['#owner-signup-form', submitOwnerSignup],
        ['#owner-signup-confirm-form', submitOwnerSignupCode],
      ],
    },
    'owner-setup': {
      initialize: initializeOwnerSetup,
      form: '#owner-setup-form',
      submit: submitOwnerSetup,
    },
    'owner-verify-email': {
      initialize: initializeOwnerEmailVerification,
      forms: [
        ['#owner-email-request-form', submitOwnerEmailVerificationRequest],
        ['#owner-email-confirm-form', submitOwnerEmailVerificationConfirm],
      ],
    },
    'owner-forgot-password': {
      initialize: initializeOwnerForgotPassword,
      form: '#owner-forgot-password-form',
      submit: submitOwnerForgotPassword,
    },
    'owner-reset-password': {
      initialize: initializeOwnerResetPassword,
      form: '#owner-reset-password-form',
      submit: submitOwnerPasswordReset,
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
  if (handler.forms) {
    for (const [form, submit] of handler.forms) $(form).addEventListener('submit', submit);
  }
  if (handler.initialize) handler.initialize();
})();
