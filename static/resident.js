(() => {
  const $ = selector => document.querySelector(selector);
  const loginPanel = $('#login-panel');
  const portal = $('#resident-portal');
  const loginStatus = $('#login-status');
  const portalStatus = $('#portal-status');
  let csrfToken = '';
  let challengeId = '';
  let otpRequestId = 0;
  let deferredInstallPrompt = null;
  let residentHasPassword = false;
  let residentAuthenticationMethod = 'email_code';

  function escapeHTML(value) {
    return String(value ?? '').replace(/[&<>"']/g, character => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    })[character]);
  }

  function currency(paise) {
    return `₹${(Number(paise || 0) / 100).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }

  async function api(path, options = {}) {
    const headers = new Headers(options.headers || {});
    const method = (options.method || 'GET').toUpperCase();
    if (!['GET', 'HEAD', 'OPTIONS'].includes(method) && csrfToken) headers.set('X-CSRF-Token', csrfToken);
    if (options.body && !(options.body instanceof FormData) && !headers.has('Content-Type')) {
      headers.set('Content-Type', 'application/json');
    }
    const response = await fetch(path, {
      ...options,
      method,
      headers,
      credentials: 'same-origin',
      cache: 'no-store',
    });
    const payload = await response.json().catch(() => null);
    if (!response.ok) throw new Error(payload?.detail || 'The request could not be completed.');
    return payload;
  }

  function setSignedIn(signedIn) {
    loginPanel.hidden = signedIn;
    portal.hidden = !signedIn;
  }

  function configurePasswordSettings(session) {
    residentHasPassword = Boolean(session.has_password);
    residentAuthenticationMethod = session.authentication_method || 'email_code';
    const currentPasswordField = $('#resident-current-password-field');
    currentPasswordField.hidden = !residentHasPassword || residentAuthenticationMethod !== 'password';
    $('#resident-current-password').required = !currentPasswordField.hidden;
    $('#resident-password-guidance').textContent = residentHasPassword
      ? residentAuthenticationMethod === 'email_code'
        ? 'Your email code was verified. You can set a new password here if you forgot the old one.'
        : 'To change your password, enter your current password.'
      : 'Create a password for faster sign-in next time. Email-code sign-in remains available for recovery.';
    $('#resident-password-settings').open = residentAuthenticationMethod === 'email_code';
  }

  function clearPortalData() {
    ['#resident-name', '#resident-hostel', '#rent-amount', '#rent-status', '#rent-due', '#room-name',
      '#room-bed', '#room-address', '#owner-call', '#payment-list', '#today-menu', '#announcement-list',
      '#complaint-list', '#vacate-list'].forEach(selector => {
      const element = $(selector);
      if (element) {
        if (element.matches('a')) {
          element.removeAttribute('href');
          element.textContent = 'Call owner';
        }
        else element.replaceChildren();
      }
    });
  }

  function renderDashboard(data) {
    $('#resident-name').textContent = data.resident;
    $('#resident-hostel').textContent = data.hostel;
    $('#rent-amount').textContent = currency(data.monthly_rent_paise);
    $('#rent-status').textContent = data.rent_status === 'paid' ? 'Paid' : `${currency(data.balance_paise)} pending`;
    $('#rent-status').className = data.rent_status === 'paid' ? 'status-pill paid' : 'status-pill pending';
    $('#rent-due').textContent = `Due date: ${data.due_date}`;
    $('#room-name').textContent = `Room ${data.room}`;
    $('#room-bed').textContent = `Floor ${data.floor} · Bed ${data.bed}`;
    $('#room-address').textContent = data.address || 'Hostel address not provided.';
    const ownerCall = $('#owner-call');
    const ownerDigits = String(data.owner_phone || '').replace(/\D/g, '');
    ownerCall.href = ownerDigits ? `tel:${ownerDigits}` : '#';
    ownerCall.hidden = !ownerDigits;
    $('#payment-list').innerHTML = data.payments.length
      ? data.payments.map(payment => `<article class="list-item"><div><strong>${currency(payment.amount_paise)}</strong><small>${escapeHTML(payment.effective_date)} · ${escapeHTML(payment.billing_period)}</small><small>${escapeHTML(payment.description)}</small></div><a class="text-link" href="${escapeHTML(payment.receipt_url)}" download>Download receipt</a></article>`).join('')
      : '<p class="empty-state">Your payment history will appear here.</p>';
    $('#today-menu').innerHTML = data.menu.length
      ? data.menu.map(item => `<article class="post"><h3>${escapeHTML(item.title)}</h3><p>${escapeHTML(item.body)}</p></article>`).join('')
      : '<p class="empty-state">No menu has been posted for today.</p>';
    $('#announcement-list').innerHTML = data.announcements.length
      ? data.announcements.map(item => `<article class="post"><h3>${escapeHTML(item.title)}</h3><p>${escapeHTML(item.body)}</p><small>${escapeHTML(new Date(item.created_at).toLocaleString())}</small></article>`).join('')
      : '<p class="empty-state">No announcements yet.</p>';
    $('#complaint-list').innerHTML = data.complaints.length
      ? data.complaints.map(item => `<article class="list-item"><div><strong>${escapeHTML(item.subject)}</strong><small>${escapeHTML(item.created_at)}</small><p>${escapeHTML(item.description)}</p>${item.owner_note ? `<p class="owner-note">Owner: ${escapeHTML(item.owner_note)}</p>` : ''}${item.photo_url ? `<a class="text-link" href="${escapeHTML(item.photo_url)}" target="_blank" rel="noopener noreferrer">View photo</a>` : ''}</div><span class="status-pill ${escapeHTML(item.status)}">${escapeHTML(item.status.replace('_', ' '))}</span></article>`).join('')
      : '<p class="empty-state">No complaints sent.</p>';
    $('#vacate-list').innerHTML = data.vacate_requests.length
      ? data.vacate_requests.map(item => `<article class="list-item"><div><strong>Planned vacate: ${escapeHTML(item.planned_checkout_date)}</strong><small>${escapeHTML(item.reason || 'No note')}</small>${item.owner_response ? `<p class="owner-note">Owner: ${escapeHTML(item.owner_response)}</p>` : ''}</div><span class="status-pill ${escapeHTML(item.status)}">${escapeHTML(item.status)}</span></article>`).join('')
      : '<p class="empty-state">No vacate requests yet.</p>';
  }

  async function loadDashboard() {
    const data = await api('/api/resident/dashboard');
    renderDashboard(data);
    setSignedIn(true);
  }

  $('#password-form').addEventListener('submit', async event => {
    event.preventDefault();
    loginStatus.textContent = 'Signing in…';
    try {
      const payload = await api('/api/resident/login/password', {
        method: 'POST',
        body: JSON.stringify({
          email: $('#resident-email').value.trim(),
          password: $('#resident-password').value,
        }),
      });
      csrfToken = payload.csrf_token;
      configurePasswordSettings(payload);
      $('#resident-password').value = '';
      loginStatus.textContent = '';
      await loadDashboard();
    } catch (error) {
      loginStatus.textContent = error.message;
    }
  });

  const requestEmailCodeButton = $('#use-email-code');
  requestEmailCodeButton.addEventListener('click', async () => {
    const emailInput = $('#resident-email');
    if (!emailInput.reportValidity()) return;
    if (requestEmailCodeButton.disabled) return;
    const requestId = ++otpRequestId;
    const requestedEmail = emailInput.value.trim();
    requestEmailCodeButton.disabled = true;
    loginStatus.textContent = 'Sending a code…';
    try {
      const payload = await api('/api/resident/login/request', {
        method: 'POST',
        body: JSON.stringify({ email: requestedEmail }),
      });
      if (requestId !== otpRequestId) return;
      if (emailInput.value.trim() !== requestedEmail) {
        loginStatus.textContent = 'The email changed while the code was being sent. Request a new code.';
        return;
      }
      challengeId = payload.challenge_id;
      $('#password-form').hidden = true;
      $('#otp-form').hidden = false;
      loginStatus.textContent = payload.message;
      $('#resident-otp').focus();
    } catch (error) {
      if (requestId === otpRequestId) loginStatus.textContent = error.message;
    } finally {
      if (requestId === otpRequestId) requestEmailCodeButton.disabled = false;
    }
  });

  $('#otp-form').addEventListener('submit', async event => {
    event.preventDefault();
    loginStatus.textContent = 'Verifying code…';
    try {
      const payload = await api('/api/resident/login/verify', {
        method: 'POST',
        body: JSON.stringify({ challenge_id: challengeId, code: $('#resident-otp').value.trim() }),
      });
      csrfToken = payload.csrf_token;
      configurePasswordSettings(payload);
      loginStatus.textContent = '';
      $('#otp-form').reset();
      await loadDashboard();
    } catch (error) {
      loginStatus.textContent = error.message;
    }
  });

  $('#use-password').addEventListener('click', () => {
    otpRequestId += 1;
    requestEmailCodeButton.disabled = false;
    challengeId = '';
    $('#password-form').hidden = false;
    $('#otp-form').hidden = true;
    $('#resident-otp').value = '';
    loginStatus.textContent = '';
    $('#resident-password').focus();
  });

  $('#resident-password-form').addEventListener('submit', async event => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector('button[type="submit"]');
    const status = $('#resident-password-status');
    const password = form.elements.namedItem('password').value;
    const confirmation = form.elements.namedItem('password_confirmation').value;
    if (password !== confirmation) {
      status.textContent = 'The new passwords do not match.';
      return;
    }
    button.disabled = true;
    status.textContent = 'Saving password…';
    try {
      const result = await api('/api/resident/password', {
        method: 'PUT',
        body: JSON.stringify({
          current_password: form.elements.namedItem('current_password').value,
          password,
        }),
      });
      configurePasswordSettings(result);
      form.reset();
      $('#resident-password-settings').open = true;
      status.textContent = 'Password saved. You can sign in with your email and password.';
    } catch (error) {
      status.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });

  $('#complaint-form').addEventListener('submit', async event => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    portalStatus.textContent = 'Preparing complaint…';
    try {
      const photoInput = form.elements.namedItem('photo');
      const payload = new FormData(form);
      const file = photoInput.files[0];
      if (file) {
        const prepared = await window.prepareImageForUpload(
          file,
          message => { portalStatus.textContent = message; },
        );
        payload.set('photo', prepared, prepared.name);
      }
      portalStatus.textContent = 'Sending complaint…';
      await api('/api/resident/complaints', { method: 'POST', body: payload });
      form.reset();
      await loadDashboard();
      portalStatus.textContent = 'Your complaint was sent to the owner.';
    } catch (error) {
      portalStatus.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });

  $('#vacate-form').addEventListener('submit', async event => {
    event.preventDefault();
    const formData = new FormData(event.currentTarget);
    const button = event.currentTarget.querySelector('button[type="submit"]');
    button.disabled = true;
    portalStatus.textContent = 'Sending vacate request…';
    try {
      await api('/api/resident/vacate-requests', {
        method: 'POST',
        body: JSON.stringify({
          planned_checkout_date: formData.get('planned_checkout_date'),
          reason: formData.get('reason'),
        }),
      });
      event.currentTarget.reset();
      await loadDashboard();
      portalStatus.textContent = 'Your vacate request was sent to the owner.';
    } catch (error) {
      portalStatus.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });

  $('#resident-logout').addEventListener('click', async () => {
    let logoutError = '';
    try {
      await api('/api/resident/session/logout', { method: 'POST', body: JSON.stringify({}) });
    } catch (error) {
      logoutError = error.message;
    }
    csrfToken = '';
    clearPortalData();
    setSignedIn(false);
    $('#password-form').reset();
    $('#password-form').hidden = false;
    $('#otp-form').hidden = true;
    $('#resident-password-form').reset();
    $('#resident-password-status').textContent = '';
    loginStatus.textContent = logoutError || 'You have signed out.';
  });

  const installButton = $('#install-resident-app');
  window.addEventListener('beforeinstallprompt', event => {
    event.preventDefault();
    deferredInstallPrompt = event;
    installButton.hidden = false;
  });
  installButton.addEventListener('click', async () => {
    if (deferredInstallPrompt) {
      await deferredInstallPrompt.prompt();
      deferredInstallPrompt = null;
      installButton.hidden = true;
    }
  });
  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/resident/service-worker.js', { scope: '/resident/' })
      .catch(error => console.error('Resident app offline setup failed:', error));
  }

  api('/api/resident/session')
    .then(async session => {
      csrfToken = session.csrf_token;
      configurePasswordSettings(session);
      await loadDashboard();
    })
    .catch(() => setSignedIn(false));
})();
