(() => {
  const $ = (selector, root = document) => root.querySelector(selector);
  const landingScreen = $('#landing-screen');
  const hostelApp = $('#hostel-app');
  const platformApp = $('#platform-app');
  const joinForm = $('#join-form');
  const joinModal = $('#join-modal');
  const residentDetailsModal = $('#resident-details-modal');
  const residentDetailsContent = $('#resident-details-content');
  const residentProfileActionsContainer = $('#resident-profile-actions');
  const residentProfileFormContainer = $('#resident-profile-form-container');
  const residentDocumentUploads = $('#resident-document-uploads');
  const roomChargesModal = $('#room-charges-modal');
  const floorSelect = $('#floor-select');
  const roomSelect = $('#room-select');
  const bedSelect = $('#bed-select');
  const monthlyRentInput = $('#monthly-rent');
  const joiningDate = $('#checkin-input');
  const paymentDate = $('#payment-date');
  const emergencyContactInput = $('#emergency-contact-input');
  const emergencyRelationshipInput = $('#emergency-relationship-input');
  const emergencyRelationshipField = $('#emergency-relationship-field');
  const purposeInput = $('#purpose-of-stay-input');
  const purposeOtherInput = $('#purpose-other-input');
  const purposeOtherField = $('#purpose-other-field');
  const platformOwnerPassword = $('#client-owner-password');
  const platformPasswordRules = {
    length: password => Array.from(password).length >= 8,
    uppercase: password => /[A-Z]/.test(password),
    lowercase: password => /[a-z]/.test(password),
    number: password => /[0-9]/.test(password),
    special: password => Array.from(password).some(character => {
      const code = character.codePointAt(0);
      return (code >= 33 && code <= 47)
        || (code >= 58 && code <= 64)
        || (code >= 91 && code <= 96)
        || (code >= 123 && code <= 126);
    }),
  };
  const optionalResidentDetails = $('#join-optional-details');
  const state = { user: null, summary: null, rooms: [], residents: [], payments: [], residentPagination: { limit: 50, offset: 0, total: 0 }, exitedResidents: [], exitedResidentPagination: { limit: 50, offset: 0, total: 0 }, activity: [], activityType: 'join', activityPagination: { limit: 5, offset: 0, total: 0 }, bookings: null, newBookingIds: new Set(), platform: null, roomTypeCharges: [], roomChargeExtraShareCounts: {}, registrations: null, whatsappBroadcastStatus: null, monthlyReportSettings: null, residentServices: null };
  const HOSTEL_PHOTO_LIMIT = 10;
  const HOSTEL_PHOTO_SIZE_LIMIT = 10 * 1024 * 1024;
  const HOSTEL_PHOTO_TOTAL_LIMIT = 100 * 1024 * 1024;
  let hostelPhotosById = new Map();
  let scheduledExitResidents = [];
  let scheduledExitPagination = { limit: 50, offset: 0, total: 0, has_previous: false, has_next: false };
  let rosterImportRows = [];
  let tesseractScriptPromise;
  let csrfToken = '';
  let platformCsrfToken = '';
  let selectedPlatformHostelId = '';
  let layoutEditHostelId = '';
  let platformSetupDraft = { hostelId: '', step: 1, rooms: [] };
  const selectedStructureFloorIds = new Map();
  let toastTimer;
  let deferredInstallPrompt = null;
  let residentSearchTimer;
  let residentPageRequestId = 0;

  function updatePlatformPasswordRules() {
    if (!platformOwnerPassword) return;
    for (const [rule, passes] of Object.entries(platformPasswordRules)) {
      const item = $(`[data-password-rule="${rule}"]`);
      item.dataset.met = String(passes(platformOwnerPassword.value));
    }
  }

  function updateJoinConditionalFields() {
    emergencyRelationshipField.hidden = false;
    emergencyRelationshipInput.required = Boolean(emergencyContactInput.value.trim());
    const hasOtherPurpose = purposeInput.value === 'Other';
    purposeOtherField.hidden = !hasOtherPurpose;
    purposeOtherInput.required = hasOtherPurpose;
    if (hasOtherPurpose) optionalResidentDetails.open = true;
    if (!hasOtherPurpose) purposeOtherInput.value = '';
  }

  const bedIcon = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M3 18v-8M3 15h18v5M7 15v-5a3 3 0 0 1 3-3h7a4 4 0 0 1 4 4v4M3 20v-2m18 2v-2" stroke-linecap="round" stroke-linejoin="round"/></svg>';

  function escapeHTML(value) {
    return String(value ?? '').replace(/[&<>"']/g, character => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[character]);
  }

  function updateUploadSizeWarning(input) {
    const warning = input.closest('.field')?.querySelector('[data-upload-size-warning]');
    const file = input.files[0];
    if (file && file.size > 10 * 1024 * 1024) {
      const text = `${file.name} exceeds 10 MB. Choose a smaller file to continue.`;
      if (warning) {
        warning.textContent = text;
        warning.hidden = false;
      }
      input.setCustomValidity(text);
      return false;
    }
    if (warning) {
      warning.textContent = '';
      warning.hidden = true;
    }
    input.setCustomValidity('');
    return true;
  }

  async function apiRequest(path, options = {}, csrfRetried = false) {
    const method = (options.method || 'GET').toUpperCase();
    const headers = new Headers(options.headers || {});
    const isPlatformRequest = path.startsWith('/api/platform/');
    const token = isPlatformRequest ? platformCsrfToken : csrfToken;
    if (!['GET', 'HEAD', 'OPTIONS'].includes(method) && token) headers.set('X-CSRF-Token', token);
    if (options.body && !(options.body instanceof FormData) && !headers.has('Content-Type')) {
      headers.set('Content-Type', 'application/json');
    }
    const response = await fetch(path, { ...options, method, headers, credentials: 'same-origin' });
    const payload = response.status === 204 ? null : await response.json().catch(() => null);
    if (!response.ok) {
      if (!csrfRetried && response.status === 403 && payload?.detail === 'Refresh your session before making changes.') {
        const sessionPath = isPlatformRequest ? '/api/platform/session' : '/api/session';
        const sessionResponse = await fetch(sessionPath, { credentials: 'same-origin', cache: 'no-store' });
        const sessionPayload = await sessionResponse.json().catch(() => null);
        if (!sessionResponse.ok) {
          throw new Error(sessionPayload?.detail || 'Your session expired. Sign in again.');
        }
        if (isPlatformRequest) platformCsrfToken = sessionPayload.csrf_token;
        else csrfToken = sessionPayload.csrf_token;
        return apiRequest(path, options, true);
      }
      throw new Error(payload?.detail || 'The request could not be completed.');
    }
    return payload;
  }

  function showToast(message) {
    const toast = $('#toast');
    toast.textContent = message;
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { toast.hidden = true; }, 3500);
  }

  function showLanding() {
    csrfToken = '';
    platformCsrfToken = '';
    state.user = null;
    state.platform = null;
    landingScreen.hidden = false;
    hostelApp.hidden = true;
    platformApp.hidden = true;
  }

  function ownerLayoutNeedsSetup() {
    return state.user?.role === 'admin' && (state.hostels || []).some(hostel =>
      !hostel.floors?.some(floor => floor.rooms?.length));
  }

  function setActiveView(destination) {
    document.querySelectorAll('.page-view').forEach(view => { view.hidden = view.id !== `${destination}-view`; });
    document.querySelectorAll('.nav-button').forEach(button => {
      const active = button.dataset.view === destination;
      button.classList.toggle('active', active);
      if (active) button.setAttribute('aria-current', 'page'); else button.removeAttribute('aria-current');
    });
    const toolsMenu = $('#nav-tools');
    toolsMenu.open = ['qr', 'room-charges', 'whatsapp', 'resident-services', 'terms', 'reports', 'photos'].includes(destination);
    const viewLabels = { whatsapp: 'Announcements', 'resident-services': 'Resident services', 'scheduled-exits': 'Scheduled exits', photos: 'Hostel photos', terms: 'Terms and conditions', reports: 'Monthly reports', registrations: 'Registration', bookings: 'Visit requests', payments: 'Payments received', qr: 'Vacancy QR' };
    $('#crumb-view').textContent = viewLabels[destination] || destination.charAt(0).toUpperCase() + destination.slice(1);
  }

  function showDashboard(user) {
    state.user = user;
    landingScreen.hidden = true;
    $('#guest-listing-section').hidden = user.role !== 'admin';
    $('#staff-identity').textContent = `${user.username} · ${user.role}`;
    $('#owner-referral-card').hidden = user.role !== 'admin';
    $('#owner-referral-code').textContent = user.owner_referral_code || '';
    const layoutLocked = ownerLayoutNeedsSetup();
    document.querySelectorAll('.nav-button').forEach(button => {
      const ownerOnly = button.dataset.view === 'qr' || button.hasAttribute('data-admin-only');
      button.hidden = layoutLocked
        ? button.dataset.view !== 'rooms'
        : ownerOnly && user.role !== 'admin';
    });
    document.querySelectorAll('.open-join, .pending-visits, [data-goto]').forEach(element => {
      element.hidden = layoutLocked;
    });
    $('#nav-tools').hidden = layoutLocked;
    $('#whatsapp-broadcast-section').hidden = user.role !== 'admin';
    $('#send-payment-reminders').hidden = layoutLocked || user.role !== 'admin';
    $('#registration-admin-section').hidden = user.role !== 'admin';
    $('#registration-applications-section').hidden = user.role !== 'admin';
    $('#roster-import-section').hidden = layoutLocked || user.role !== 'admin';
    $('.side-note').hidden = layoutLocked;
    if (layoutLocked) setActiveView('rooms');
    platformApp.hidden = true;
    hostelApp.hidden = false;
    renderSubscriptionStatus();
  }

  function renderSubscriptionStatus() {
    const subscription = state.summary?.subscription;
    const card = $('#owner-subscription-card');
    const locked = Boolean(subscription && !subscription.active);
    hostelApp.classList.toggle('subscription-locked', locked);
    card.hidden = !subscription || subscription.status === 'grandfathered';
    if (card.hidden) return;
    card.classList.toggle('subscription-expired', locked);
    $('#owner-subscription-title').textContent = locked
      ? 'Subscription required'
      : subscription.status === 'trial'
        ? 'Free trial active'
        : 'Subscription active';
    $('#owner-subscription-message').textContent = locked
      ? `Your 15-day free trial ended on ${formatDate(subscription.trial_ends_at.slice(0, 10))}. Ask the platform administrator to record a ₹500 payment for the current or a future month.`
      : subscription.status === 'trial'
        ? `${subscription.days_remaining} day${subscription.days_remaining === 1 ? '' : 's'} remaining. After the trial, a ₹500 monthly payment is required.`
        : 'Your ₹500 monthly subscription is active.';
  }

  function showPlatformDashboard(user) {
    state.user = user;
    landingScreen.hidden = true;
    hostelApp.hidden = true;
    platformApp.hidden = false;
    $('#platform-identity').textContent = user.username;
  }

  function showPlatformStep(step) {
    document.querySelectorAll('.platform-step-panel').forEach(panel => {
      panel.hidden = panel.id !== `platform-${step}-step`;
    });
    document.querySelectorAll('.platform-steps [data-platform-step]').forEach(button => {
      if (button.dataset.platformStep === step) button.setAttribute('aria-current', 'step');
      else button.removeAttribute('aria-current');
    });
  }

  function formatDate(value) {
    if (!value) return '—';
    return new Intl.DateTimeFormat('en-IN', { day: 'numeric', month: 'short', year: 'numeric' })
      .format(new Date(`${value}T00:00:00`));
  }

  function formatDateTime(value) {
    if (!value) return '—';
    return new Intl.DateTimeFormat('en-IN', {
      day: 'numeric',
      month: 'short',
      hour: 'numeric',
      minute: '2-digit',
    }).format(new Date(value));
  }

  function formatCurrency(paise) {
    return new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR' }).format((paise || 0) / 100);
  }

  function formatFileSize(bytes) {
    return bytes >= 1024 * 1024
      ? `${(bytes / (1024 * 1024)).toFixed(1)} MB`
      : `${Math.ceil(bytes / 1024)} KB`;
  }

  function availableBeds(room) {
    return room.beds.filter(bed => !bed.occupied).map(bed => bed.number);
  }

  function floorLabel(number) {
    const suffix = number % 100 >= 11 && number % 100 <= 13
      ? 'th'
      : ({ 1: 'st', 2: 'nd', 3: 'rd' }[number % 10] || 'th');
    return `${number}${suffix} Floor`;
  }

  function platformFloorLabel(floor, floors = []) {
    const labels = { basement: 'Basement', ground: 'Ground floor', penthouse: 'Pent house' };
    if (labels[floor.floor_type]) return labels[floor.floor_type];
    const groundFloor = floors.find(item => item.floor_type === 'ground');
    const basementFloor = floors.find(item => item.floor_type === 'basement');
    const referenceFloor = groundFloor || basementFloor;
    const ordinal = referenceFloor ? floor.floor_number - referenceFloor.floor_number : floor.floor_number;
    return floorLabel(ordinal);
  }

  function hostelDetailsMarkup(hostel) {
    const details = [
      hostel.address && `Address: ${hostel.address}`,
      hostel.owner_mobile && `Owner mobile: ${hostel.owner_mobile}`,
      hostel.location && `Location: ${hostel.location}`,
    ].filter(Boolean);
    return details.length ? `<div class="hostel-details">${details.map(escapeHTML).join(' · ')}</div>` : '';
  }

  function renderBeds(room) {
    return room.beds.map(bed => {
      const status = bed.occupied ? (bed.vacating ? 'vacating' : 'occupied') : bed.reserved ? 'reserved' : 'available';
      const className = bed.occupied ? (bed.vacating ? 'vacating' : 'filled') : bed.reserved ? 'reserved' : '';
      return `<span class="bed ${className}" title="Bed ${bed.number} ${status}" aria-label="Bed ${bed.number} ${status}">${bedIcon}<span class="bed-number">${bed.number}</span></span>`;
    }).join('');
  }

  function renderBedOptions() {
    const room = state.rooms.find(item => item.id === roomSelect.value);
    const bedNumbers = room ? availableBeds(room) : [];
    bedSelect.innerHTML = bedNumbers.length
      ? `<option value="" selected disabled>Choose a bed</option>${bedNumbers.map(number => `<option value="${number}">Bed ${number}</option>`).join('')}`
      : `<option value="" selected disabled>${room ? 'No beds available' : 'Choose a room first'}</option>`;
    bedSelect.disabled = !bedNumbers.length;
    updateMonthlyRentFromRoom(room);
  }

  function availableRooms() {
    return state.rooms.filter(room => room.available_beds > 0 && !room.reserved);
  }

  function floorOptionsForRooms(rooms) {
    const floors = new Map();
    rooms.forEach(room => {
      if (!floors.has(room.floor_id)) floors.set(room.floor_id, room);
    });
    return [...floors.entries()].map(([floorId, room]) =>
      `<option value="${escapeHTML(floorId)}">${escapeHTML(room.hostel_name)} · ${floorLabel(room.floor_number)}</option>`
    ).join('');
  }

  function roomOptionsForFloor(rooms, floorId, selectedRoomId = '') {
    const roomsOnFloor = rooms.filter(room => room.floor_id === floorId);
    roomSelect.innerHTML = floorId
      ? `<option value="" selected disabled>Choose a room</option>${roomsOnFloor.map(room => `<option value="${escapeHTML(room.id)}">Room ${escapeHTML(room.room_number)} · ${room.available_beds} open${room.monthly_rent_paise ? ` · ${escapeHTML(formatCurrency(room.monthly_rent_paise))}/month` : ''}</option>`).join('')}`
      : '<option value="" selected disabled>Choose a floor first</option>';
    roomSelect.disabled = !floorId || !roomsOnFloor.length;
    if (roomsOnFloor.some(room => room.id === selectedRoomId)) roomSelect.value = selectedRoomId;
    renderBedOptions();
  }

  function roomRateInputValue(room) {
    return room?.monthly_rent_paise ? (room.monthly_rent_paise / 100).toFixed(2) : '';
  }

  function updateMonthlyRentFromRoom(room) {
    if (monthlyRentInput.dataset.roomRateDefault === 'false') return;
    monthlyRentInput.value = roomRateInputValue(room);
    monthlyRentInput.dataset.roomRateDefault = 'true';
    updateAmountDueFromRoom();
  }

  function updateAmountDueFromRoom() {
    const amountDue = $('#amount-due');
    if ($('#payment-status').value !== 'unpaid') return;
    if (amountDue.dataset.rateDefault === 'false') return;
    amountDue.value = monthlyRentInput.value;
    amountDue.dataset.rateDefault = 'true';
  }

  function renderRooms() {
    const openRooms = availableRooms();
    const previousFloor = floorSelect.value;
    const previousRoom = roomSelect.value;
    const floorOptions = floorOptionsForRooms(openRooms);
    floorSelect.innerHTML = `<option value="" selected disabled>${openRooms.length ? 'Choose a floor' : 'No floors with available beds'}</option>${floorOptions}`;
    if ([...floorSelect.options].some(option => option.value === previousFloor)) {
      floorSelect.value = previousFloor;
    }
    roomOptionsForFloor(openRooms, floorSelect.value, previousRoom);
    renderHostelStructure();
    renderRoomTypeCharges();

    $('#stat-occupied').textContent = String(state.summary.occupied);
    $('#stat-available').textContent = String(state.summary.available);
    $('#stat-pending-count').textContent = String(state.summary.unpaid_count);
    $('#stat-outstanding-text').textContent = `${formatCurrency(state.summary.outstanding_paise)} outstanding`;
    $('#stat-paid-count').textContent = String(state.summary.paid_count);
    $('#stat-paid-text').textContent = `${formatCurrency(state.summary.received_this_month_paise)} net received this month`;
  }

  function roomTypeControl(hostel, id = 'room-ac-type', selectedAcType = '') {
    if (hostel.ac_type === 'ac') {
      return `<div class="field room-ac-type-field"><label>Room type</label><div class="room-type-static">AC</div><input type="hidden" name="ac_type" value="ac"></div>`;
    }
    return `<div class="field room-ac-type-field"><label for="${escapeHTML(id)}">Room type</label><select id="${escapeHTML(id)}" name="ac_type" required><option value="" ${selectedAcType ? '' : 'selected'} disabled>Select AC type</option><option value="ac" ${selectedAcType === 'ac' ? 'selected' : ''}>AC</option><option value="non_ac" ${selectedAcType === 'non_ac' ? 'selected' : ''}>Non-AC</option></select></div>`;
  }

  function renderRoomTile(room, canManage) {
    const deleteButton = canManage
      ? `<div class="room-structure-actions"><button class="delete-room-button" type="button" data-delete-room="${escapeHTML(room.id)}" ${room.occupied || room.reserved ? 'disabled title="Check residents out or cancel the visit before deleting this room."' : ''}>Delete room</button></div>`
      : '';
    const editNumberButton = canManage
      ? `<button class="room-number-edit-trigger" type="button" data-edit-room-number="${escapeHTML(room.id)}" aria-expanded="false">Edit number</button>`
      : '';
    const editBedCountButton = state.user?.role === 'admin'
      ? `<button class="room-bed-count-trigger" type="button" data-edit-room-beds="${escapeHTML(room.id)}" aria-expanded="false">Edit beds</button>`
      : '';
    const editNumberForm = canManage
      ? `<form class="room-number-edit-form" data-room-number-edit-form data-room-id="${escapeHTML(room.id)}" hidden><label for="room-number-edit-${escapeHTML(room.id)}">Room number</label><div class="room-number-edit-controls"><input id="room-number-edit-${escapeHTML(room.id)}" name="room_number" value="${escapeHTML(room.room_number)}" maxlength="20" pattern="[A-Za-z0-9][A-Za-z0-9._-]*" required><button class="primary-button" type="submit">Save</button><button class="secondary-button" type="button" data-cancel-room-number-edit>Cancel</button></div><div class="field-help">Bed assignments and resident history stay linked to this room.</div></form>`
      : '';
    const editBedCountForm = state.user?.role === 'admin'
      ? `<form class="room-number-edit-form" data-room-bed-count-form data-room-id="${escapeHTML(room.id)}" hidden><label for="room-bed-count-${escapeHTML(room.id)}">Beds in Room ${escapeHTML(room.room_number)}</label><div class="room-number-edit-controls"><input id="room-bed-count-${escapeHTML(room.id)}" name="share_count" type="number" min="1" max="20" step="1" value="${room.share_count}" required><button class="primary-button" type="submit">Save</button><button class="secondary-button" type="button" data-cancel-room-beds>Cancel</button></div><div class="field-help">Choose 1–20 beds. Occupied or reserved beds cannot be removed. Room rent stays unchanged.</div></form>`
      : '';
    const badge = room.reserved
      ? `<span class="room-pill reserved">Reserved by ${escapeHTML(room.reservation_name)} · ${escapeHTML(room.reservation_visit_time)}</span>`
      : `<span class="room-pill">${room.available_beds} open</span>`;
    const monthlyCharge = room.monthly_rent_paise > 0 ? ` · ${formatCurrency(room.monthly_rent_paise)}/month` : '';
    const roomType = room.ac_type === 'ac' ? 'AC' : 'Non-AC';
    const vacatingText = room.vacating ? ` · ${room.vacating} vacating` : '';
    return `<article class="room-structure-tile ${room.reserved ? 'reserved' : ''}"><div class="room-tile-top"><div><div class="room-id"><span>Room ${escapeHTML(room.room_number)}</span>${editNumberButton}${editBedCountButton}</div><div class="room-type">${room.share_count}-share · ${roomType} · ${room.occupied}/${room.share_count} occupied${vacatingText}${monthlyCharge}</div></div>${badge}</div>${editNumberForm}${editBedCountForm}<div class="beds" aria-label="${room.occupied} occupied, ${room.vacating} vacating, ${room.available_beds} available">${renderBeds(room)}</div>${deleteButton}</article>`;
  }

  function roomLayoutCopyPlan(sourceFloor, targetFloor) {
    const rooms = [];
    for (const room of sourceFloor.rooms) {
      const sourceNumber = String(room.room_number);
      if (!/^[0-9]+$/.test(sourceNumber)) {
        return { error: `Room ${sourceNumber} is not numeric and cannot be renumbered automatically.` };
      }
      const suffix = sourceNumber.slice(-2).padStart(2, '0');
      if (Number(suffix) < 1) {
        return { error: `Room ${sourceNumber} must end in a suffix from 01 to 99.` };
      }
      rooms.push({
        roomNumber: `${targetFloor.floor_number}${suffix}`,
        shareCount: Number(room.share_count),
        acType: room.ac_type || 'non_ac',
      });
    }
    return { rooms };
  }

  function updateRoomCopyPreview(form) {
    const hostel = state.hostels.find(item => item.id === form.dataset.hostelId);
    const targetFloor = hostel?.floors.find(floor => floor.id === form.dataset.floorId);
    const sourceFloorId = form.querySelector('[data-copy-layout-source]')?.value;
    const sourceFloor = hostel?.floors.find(floor => floor.id === sourceFloorId);
    const preview = form.querySelector('[data-copy-layout-preview]');
    const submit = form.querySelector('[data-copy-layout-submit]');
    if (!hostel || !targetFloor || !sourceFloor || !preview || !submit) return;
    const plan = roomLayoutCopyPlan(sourceFloor, targetFloor);
    if (plan.error || !plan.rooms.length) {
      preview.innerHTML = `<p class="room-layout-error">${escapeHTML(plan.error || 'The selected floor has no rooms to copy.')}</p>`;
      submit.disabled = true;
      return;
    }
    const plannedNumbers = plan.rooms.map(room => room.roomNumber.toLocaleLowerCase());
    if (plannedNumbers.some((roomNumber, index) => plannedNumbers.indexOf(roomNumber) !== index)) {
      preview.innerHTML = '<p class="room-layout-error">The source layout has repeated room-number suffixes. Correct the source floor before copying.</p>';
      submit.disabled = true;
      return;
    }
    const conflicts = targetFloor.rooms.length > 0 || plan.rooms.some(targetRoom =>
      targetFloor.rooms.some(room => String(room.room_number).toLocaleLowerCase() === targetRoom.roomNumber.toLocaleLowerCase()));
    if (conflicts) {
      preview.innerHTML = '<p class="room-layout-error">Choose an empty floor to copy this layout to.</p>';
      submit.disabled = true;
      return;
    }
    const bedCount = plan.rooms.reduce((total, room) => total + room.shareCount, 0);
    preview.innerHTML = `<p><strong>${plan.rooms.length} rooms · ${bedCount} beds</strong> will be added to ${escapeHTML(platformFloorLabel(targetFloor, hostel.floors))}.</p><ul>${plan.rooms.map(room => `<li>Room ${escapeHTML(room.roomNumber)} · ${room.shareCount}-share · ${room.acType === 'ac' ? 'AC' : 'Non-AC'}</li>`).join('')}</ul><p class="field-help">Room rates will use this floor's saved room type charges.</p>`;
    submit.disabled = false;
  }

  function updateRoomLayoutMode(form) {
    const copyLayout = form.querySelector('[data-copy-layout-toggle]')?.checked || false;
    const singleFields = form.querySelector('[data-single-room-fields]');
    const copyFields = form.querySelector('[data-copy-layout-fields]');
    if (!singleFields || !copyFields) return;
    singleFields.hidden = copyLayout;
    copyFields.hidden = !copyLayout;
    singleFields.querySelectorAll('input, select, button').forEach(control => { control.disabled = copyLayout; });
    copyFields.querySelectorAll('input, select, button').forEach(control => { control.disabled = !copyLayout; });
    if (copyLayout) updateRoomCopyPreview(form);
  }

  function renderFloorRoomForm(hostel, targetFloor) {
    const sharingOptions = Array.from({ length: 20 }, (_, index) =>
      `<option value="${index + 1}" ${index + 1 === 4 ? 'selected' : ''}>${index + 1} sharing</option>`
    ).join('');
    const sourceFloors = targetFloor.rooms.length
      ? []
      : hostel.floors.filter(floor => floor.id !== targetFloor.id && floor.rooms.length);
    const previousSources = sourceFloors
      .filter(floor => Number(floor.floor_number) < Number(targetFloor.floor_number))
      .sort((left, right) => Number(left.floor_number) - Number(right.floor_number));
    const defaultSource = previousSources[previousSources.length - 1] || sourceFloors[0];
    const copyToggle = sourceFloors.length
      ? `<label class="room-layout-toggle"><input type="checkbox" data-copy-layout-toggle> <span>Copy same layout from another floor</span></label>`
      : '';
    const copyFields = sourceFloors.length
      ? `<div class="room-layout-copy" data-copy-layout-fields hidden><div class="field"><label for="copy-layout-source-${escapeHTML(hostel.id)}-${escapeHTML(targetFloor.id)}">Copy layout from</label><select id="copy-layout-source-${escapeHTML(hostel.id)}-${escapeHTML(targetFloor.id)}" name="source_floor_id" data-copy-layout-source required>${sourceFloors.map(floor => `<option value="${escapeHTML(floor.id)}" ${floor.id === defaultSource.id ? 'selected' : ''}>${escapeHTML(platformFloorLabel(floor, hostel.floors))} · ${floor.rooms.length} rooms</option>`).join('')}</select></div><div class="room-layout-preview" data-copy-layout-preview aria-live="polite"></div><button class="primary-button" type="submit" data-copy-layout-submit>Copy layout to this floor</button></div>`
      : '';
    return `<form class="structure-form room-layout-form" data-room-layout-form data-hostel-id="${escapeHTML(hostel.id)}" data-floor-id="${escapeHTML(targetFloor.id)}"><div class="room-form-title">Add rooms to ${escapeHTML(platformFloorLabel(targetFloor, hostel.floors))}</div>${copyToggle}<div class="structure-form-fields" data-single-room-fields><div class="field room-number-field"><label for="owner-room-number-${escapeHTML(targetFloor.id)}">Room number</label><input id="owner-room-number-${escapeHTML(targetFloor.id)}" name="room_number" required maxlength="20" placeholder="e.g. ${targetFloor.floor_number}05"></div><div class="field share-field"><label for="owner-room-share-${escapeHTML(targetFloor.id)}">Room sharing</label><select id="owner-room-share-${escapeHTML(targetFloor.id)}" name="share_count" required>${sharingOptions}</select></div>${roomTypeControl(hostel, `owner-room-type-${targetFloor.id}`)}<button class="primary-button" type="submit" data-single-room-submit>Add room</button></div>${copyFields}</form>`;
  }

  function roomTypeChargeRowMarkup(hostel, hostelRooms, rateTypes, floorType, shareCount) {
    const placeholders = { 2: '10000', 3: '8500', 4: '7500' };
    const rates = rateTypes.map(([acType, label]) => {
      const savedCharge = state.roomTypeCharges.find(charge => charge.hostel_id === hostel.id && charge.floor_type === floorType && charge.share_count === shareCount && (charge.ac_type || 'non_ac') === acType);
      const roomRates = hostelRooms.filter(room => room.floor_type === floorType && room.share_count === shareCount && (room.ac_type || 'non_ac') === acType).map(room => room.monthly_rent_paise);
      const uniqueRates = [...new Set(roomRates)];
      const inheritedRate = uniqueRates.length === 1 && uniqueRates[0] > 0 ? uniqueRates[0] : null;
      const value = savedCharge
        ? (savedCharge.monthly_rent_paise / 100).toFixed(2)
        : inheritedRate === null ? '' : (inheritedRate / 100).toFixed(2);
      const name = `monthly_rent_${floorType}_${shareCount}_${acType}`;
      return `<div class="room-charge-field"><label for="room-charge-${escapeHTML(hostel.id)}-${floorType}-${shareCount}-${acType}">${label} · INR/month</label><input id="room-charge-${escapeHTML(hostel.id)}-${floorType}-${shareCount}-${acType}" name="${name}" data-floor-type="${floorType}" data-share-count="${shareCount}" data-ac-type="${acType}" type="number" min="0" max="1000000" step="0.01" value="${value}" placeholder="${placeholders[shareCount] || 'Enter amount'}"></div>`;
    }).join('');
    return `<div class="room-charge-row" data-share-count="${shareCount}"><strong>${shareCount} sharing</strong><div class="room-charge-variants">${rates}</div></div>`;
  }

  function renderRoomTypeCharges() {
    const container = $('#room-charges-list');
    if (!container) return;
    container.innerHTML = state.hostels.length
      ? state.hostels.map(hostel => {
        const hostelRooms = hostel.floors.flatMap(floor => floor.rooms);
        const rateTypes = hostel.ac_type === 'ac' ? [['ac', 'AC']] : [['ac', 'AC'], ['non_ac', 'Non-AC']];
        const floorTypes = [
          ['basement', 'Basement'],
          ['ground', 'Ground floor'],
          ['standard', 'Standard floor'],
          ['penthouse', 'Pent house'],
        ];
        const visibleShareCounts = [...new Set([
          ...Array.from({ length: 6 }, (_, index) => index + 1),
          ...(state.roomChargeExtraShareCounts[hostel.id] || []),
        ])].filter(shareCount => Number.isInteger(shareCount) && shareCount >= 1 && shareCount <= 20).sort((a, b) => a - b);
        const availableShareCounts = Array.from({ length: 14 }, (_, index) => index + 7)
          .filter(shareCount => !visibleShareCounts.includes(shareCount));
        const fields = floorTypes.map(([floorType, label]) => {
          const rows = visibleShareCounts
            .map(shareCount => roomTypeChargeRowMarkup(hostel, hostelRooms, rateTypes, floorType, shareCount))
            .join('');
          return `<details class="room-charge-floor" data-room-charge-floor="${floorType}"${floorType === 'standard' ? ' open' : ''}><summary>${label}</summary><div class="room-charge-fields">${rows}</div></details>`;
        }).join('');
        const addControl = availableShareCounts.length
          ? `<div class="room-charge-add-controls"><label for="room-charge-add-${escapeHTML(hostel.id)}">Add sharing type</label><select id="room-charge-add-${escapeHTML(hostel.id)}" data-room-charge-share-selection><option value="">Choose capacity</option>${availableShareCounts.map(shareCount => `<option value="${shareCount}">${shareCount} sharing</option>`).join('')}</select><button class="room-charge-add" type="button" data-add-room-charge-sharing data-hostel-id="${escapeHTML(hostel.id)}" disabled>Add</button></div>`
          : '';
        return `<form class="room-charge-form" data-room-charges-form data-hostel-id="${escapeHTML(hostel.id)}"><div class="room-charge-form-head"><div><h3 class="room-charge-form-title">${escapeHTML(hostel.name)}</h3><div class="section-subtitle">Rates are set by floor, sharing capacity, and AC type; matching rooms update when saved.</div></div><button class="primary-button" type="submit">Save prices</button></div>${fields}${addControl}</form>`;
      }).join('')
      : '<div class="table-empty">Register a hostel client before setting room charges.</div>';
  }

  function renderHostelStructure() {
    const canManage = state.user?.role === 'admin';
    $('#room-layout-description').textContent = canManage
      ? 'Add floors in a batch, then select a floor to view its rooms. On an empty floor, copy the room layout from a floor that is already set up.'
      : 'The structure is read-only. Ask an admin to add or remove floors and rooms; you can manage residents here.';
    $('#hostel-create-wrap').hidden = !canManage;
    $('#hostel-structure').innerHTML = state.hostels.length
      ? state.hostels.map(hostel => {
        const hostelRooms = hostel.floors.reduce((total, floor) => total + floor.rooms.length, 0);
        const editingLayout = canManage && layoutEditHostelId === hostel.id;
        const editLayoutButton = canManage
          ? `<button class="secondary-button" type="button" data-toggle-layout-edit="${escapeHTML(hostel.id)}">${editingLayout ? 'Done' : 'Manage removals'}</button>`
          : '';
        const selectedFloorId = hostel.floors.some(floor => floor.id === selectedStructureFloorIds.get(hostel.id))
          ? selectedStructureFloorIds.get(hostel.id)
          : hostel.floors[0]?.id;
        if (selectedFloorId) selectedStructureFloorIds.set(hostel.id, selectedFloorId);
        const floorMarkup = hostel.floors.length
          ? `<nav class="floor-selector" aria-label="Select floor">${hostel.floors.map(floor => `<button class="floor-selector-button" type="button" data-structure-floor-tab data-hostel-id="${escapeHTML(hostel.id)}" data-floor-id="${escapeHTML(floor.id)}" aria-controls="structure-floor-${escapeHTML(floor.id)}" aria-pressed="${floor.id === selectedFloorId}"><span>${escapeHTML(platformFloorLabel(floor, hostel.floors))}</span><small>${floor.rooms.length} room${floor.rooms.length === 1 ? '' : 's'}</small></button>`).join('')}</nav>${hostel.floors.map(floor => {
            const roomsMarkup = floor.rooms.length
              ? `<div class="room-structure-grid">${floor.rooms.map(room => renderRoomTile(room, editingLayout)).join('')}</div>`
              : '<div class="floor-empty">No rooms on this floor yet.</div>';
            const deleteFloor = editingLayout
              ? `<button class="delete-room-button" type="button" data-owner-delete-floor="${escapeHTML(floor.id)}">Delete floor</button>`
              : '';
            const totalBeds = floor.rooms.reduce((total, room) => total + Number(room.share_count || 0), 0);
            const availableBeds = floor.rooms.reduce((total, room) => total + Number(room.available_beds || 0), 0);
            const vacatingBeds = floor.rooms.reduce((total, room) => total + Number(room.vacating || 0), 0);
            return `<section class="floor-group" id="structure-floor-${escapeHTML(floor.id)}" data-structure-floor-panel data-floor-id="${escapeHTML(floor.id)}" ${floor.id !== selectedFloorId ? 'hidden' : ''}><div class="floor-head"><div><h3 class="floor-title">${escapeHTML(platformFloorLabel(floor, hostel.floors))}</h3><div class="section-subtitle">${floor.rooms.length} rooms · ${totalBeds} beds · ${availableBeds} available${vacatingBeds ? ` · ${vacatingBeds} vacating` : ''}</div></div><div class="bed-status-legend" aria-label="Bed status colors"><span><i class="bed-status-dot occupied"></i>Occupied</span><span><i class="bed-status-dot vacating"></i>Vacating</span><span><i class="bed-status-dot available"></i>Vacant</span></div>${deleteFloor}</div>${roomsMarkup}${canManage ? renderFloorRoomForm(hostel, floor) : ''}</section>`;
          }).join('')}`
          : `<div class="layout-empty-state">${canManage ? 'Add your first floor using the form above.' : '<div>No floors configured yet.</div>'}</div>`;
        const highestFloorNumber = hostel.floors.reduce(
          (highest, floor) => Math.max(highest, Number(floor.floor_number)),
          0,
        );
        const remainingFloorNumbers = 99 - highestFloorNumber;
        const addFloorForm = canManage && remainingFloorNumbers > 0
          ? `<form class="structure-form" data-floor-batch-form data-hostel-id="${escapeHTML(hostel.id)}"><div class="field"><label for="owner-floor-count-${escapeHTML(hostel.id)}">Number of floors</label><input id="owner-floor-count-${escapeHTML(hostel.id)}" name="floor_count" type="number" min="1" max="${remainingFloorNumbers}" required placeholder="e.g. 5"><div class="field-help">Adds consecutive floors after the current highest floor.</div></div><div class="field"><label for="owner-floor-type-${escapeHTML(hostel.id)}">Floor type for all</label><select id="owner-floor-type-${escapeHTML(hostel.id)}" name="floor_type"><option value="standard">Standard floor</option><option value="basement">Basement</option><option value="ground">Ground floor</option><option value="penthouse">Pent house</option></select></div><button class="primary-button" type="submit">Add floors</button></form>`
          : '';
        const deleteHostelButton = '';
        return `<article class="hostel-card"><header class="hostel-card-head"><div><h2 class="hostel-card-title">${escapeHTML(hostel.name)}</h2><div class="hostel-card-meta">${hostel.floors.length} floor${hostel.floors.length === 1 ? '' : 's'} · ${hostelRooms} room${hostelRooms === 1 ? '' : 's'} · ${hostel.ac_type === 'ac' ? 'AC' : 'AC + Non AC'}</div>${hostelDetailsMarkup(hostel)}</div><div class="hostel-head-actions">${editLayoutButton}${deleteHostelButton}${addFloorForm}</div></header>${floorMarkup}</article>`;
      }).join('')
      : '<div class="table-empty">No hostels configured yet. Add your first hostel to set up floors and rooms.</div>';
    document.querySelectorAll('[data-room-layout-form]').forEach(updateRoomLayoutMode);
  }

  const familyRelationships = ['Parent', 'Spouse', 'Sibling', 'Guardian', 'Relative', 'Friend', 'Other'];

  function familyRelationshipOptions(selected = '') {
    const legacy = selected && !familyRelationships.includes(selected)
      ? `<option value="${escapeHTML(selected)}" selected>${escapeHTML(selected)}</option>`
      : '';
    return `<option value=""${selected ? '' : ' selected'}>Not provided</option>${legacy}${familyRelationships.map(value =>
      `<option value="${value}"${selected === value ? ' selected' : ''}>${value}</option>`
    ).join('')}`;
  }

  function documentFormatLabel(mediaType) {
    return ({
      'application/pdf': 'PDF',
      'image/jpeg': 'JPEG',
      'image/png': 'PNG',
      'image/webp': 'WebP',
    })[mediaType] || 'file';
  }

  function residentDocuments(resident) {
    if (!resident.documents?.length) return 'No documents';
    return resident.documents.map(document => {
      const label = document.kind === 'person_photo' ? 'Person photo' : 'Aadhaar document';
      const actions = [];
      if (document.media_type !== 'application/pdf') {
        actions.push(`<a class="document-link" href="${escapeHTML(document.preview_url)}" target="_blank" rel="noopener">View ${label}</a>`);
      }
      if (state.user?.role === 'admin') {
        actions.push(`<a class="document-link" href="${escapeHTML(document.url)}" download>Download ${label} (${documentFormatLabel(document.media_type)})</a>`);
      } else if (document.media_type === 'application/pdf') {
        actions.push('PDF download is owner-only');
      }
      return actions.join(' · ');
    }).join(' · ');
  }

  function residentProfileActions(resident) {
    if (resident.checked_out_at) return '';
    const paymentActions = resident.payment_status === 'unpaid'
      ? `${resident.amount_due_paise === 0
        ? `<button class="mark-paid-button" type="button" data-set-balance="${escapeHTML(resident.id)}">Set balance</button>`
        : `<button class="mark-paid-button" type="button" data-set-balance="${escapeHTML(resident.id)}">Edit balance</button>`}
        ${resident.amount_due_paise > 0 && resident.whatsapp_opt_in
          ? `<button class="whatsapp-button" type="button" data-whatsapp="${escapeHTML(resident.id)}">Send payment reminder</button>`
          : ''}
        <button class="mark-paid-button" type="button" data-mark-paid="${escapeHTML(resident.id)}">Mark paid</button>`
      : '';
    const checkoutActions = resident.planned_checkout_date
      ? `<span class="field-help">Planned checkout: ${escapeHTML(formatDate(resident.planned_checkout_date))}</span>
         <button class="schedule-checkout-button" type="button" data-schedule-checkout="${escapeHTML(resident.id)}">Edit exit date</button>
         <button class="schedule-checkout-button" type="button" data-cancel-checkout="${escapeHTML(resident.id)}">Cancel exit</button>`
      : `<button class="schedule-checkout-button" type="button" data-schedule-checkout="${escapeHTML(resident.id)}">Schedule exit</button>`;
    const refundMax = Math.max(0, Number(resident.net_received_paise || 0));
    const suggestedRefund = Math.min(refundMax, Number(resident.refundable_amount_paise || 0));
    return `<section class="resident-action-panel" aria-label="Resident actions">
      <h3>Actions</h3>
      <div class="resident-action-buttons">${paymentActions}${checkoutActions}
        <button class="consent-toggle" type="button" data-whatsapp-consent="${escapeHTML(resident.id)}">${resident.whatsapp_opt_in ? 'Opt out of WhatsApp' : 'Record WhatsApp opt-in'}</button>
        <button class="exit-button" type="button" data-checkout="${escapeHTML(resident.id)}" data-refund-max="${refundMax}" data-refund-suggested="${suggestedRefund}">Check out</button>
      </div>
    </section>`;
  }

  function renderResidentDetails(resident) {
    const familyContact = resident.emergency_contact
      ? `${resident.family_member_name ? `${resident.family_member_name} · ` : ''}${resident.emergency_contact_relationship ? `${resident.emergency_contact_relationship} · ` : ''}${resident.emergency_contact}`
      : 'Not recorded';
    const balance = resident.payment_status === 'unpaid'
      ? resident.amount_due_paise > 0 ? formatCurrency(resident.amount_due_paise) : 'Not entered'
      : 'None';
    const documents = residentDocuments(resident);
    const details = [
      ['Full name', resident.name],
      ['Mobile number', resident.mobile],
      ['Resident portal email', resident.email || 'Not set'],
      ['Family member', familyContact],
      ['Aadhaar number', resident.aadhaar_is_partial
        ? `Last four digits only: ${resident.aadhaar_last4}`
        : (resident.aadhaar || 'Not recorded')],
      ['Purpose of stay', resident.purpose_of_stay || 'Not recorded'],
      ['Workplace/college address', resident.office_address || 'Not recorded', true],
      ['Hostel', resident.hostel_name],
      ['Floor', floorLabel(resident.floor_number)],
      ['Room and bed', `Room ${resident.room} · Bed ${resident.bed_number}`],
      ['Joining date', formatDate(resident.joining_date)],
      ['Next payment date', formatDate(resident.payment_due_date)],
      ['Payment status', resident.payment_status === 'paid' ? 'Paid' : 'Unpaid'],
      ['Agreed monthly rent', `${formatCurrency(resident.monthly_rent_paise)} / month`],
      ['Advance amount', formatCurrency(resident.advance_amount_paise)],
      ['Refundable amount', formatCurrency(resident.refundable_amount_paise)],
      ['Outstanding balance', balance],
      ['Checked out', resident.checked_out_at ? formatDate(resident.checked_out_at.slice(0, 10)) : 'Still staying'],
      ['Rules accepted', resident.terms_accepted_at ? formatDate(resident.terms_accepted_at.slice(0, 10)) : 'Not recorded'],
    ];
    $('#resident-details-title').textContent = resident.name;
    residentDetailsContent.dataset.residentId = resident.id;
    residentDetailsContent.innerHTML = details.map(([label, value, wide]) =>
      `<div class="resident-detail${wide ? ' resident-detail-wide' : ''}"><dt>${escapeHTML(label)}</dt><dd>${escapeHTML(value)}</dd></div>`
    ).join('') + `<div class="resident-detail resident-detail-wide"><dt>Documents</dt><dd>${documents}</dd></div>`;
    residentProfileActionsContainer.innerHTML = residentProfileActions(resident);
    const otherPurpose = resident.purpose_of_stay?.match(/^Other:\s*(.*)$/);
    const purposeCategory = otherPurpose ? 'Other' : resident.purpose_of_stay || '';
    const aadhaarField = resident.aadhaar_is_partial
      ? `<div class="field"><label for="profile-aadhaar">Aadhaar number</label><input id="profile-aadhaar" name="aadhaar" type="text" inputmode="numeric" pattern="[0-9 ]{12,14}" maxlength="14" autocomplete="off" data-preserve-empty="true" placeholder="12 digits to replace partial record"><div class="field-help">Only the last four digits are stored now. Leave blank to keep them.</div></div>`
      : `<div class="field"><label for="profile-aadhaar">Aadhaar number</label><input id="profile-aadhaar" name="aadhaar" type="text" inputmode="numeric" pattern="[0-9 ]{12,14}" maxlength="14" autocomplete="off" value="${escapeHTML(resident.aadhaar || '')}" placeholder="12 digits"><div class="field-help">Optional. Full Aadhaar is visible only to authorized staff.</div></div>`;
    residentProfileFormContainer.innerHTML = resident.checked_out_at
      ? '<p class="field-help">Profile details are read-only after checkout.</p>'
      : `<form class="resident-profile-form" data-resident-profile data-resident-id="${escapeHTML(resident.id)}">
          <div class="resident-profile-heading"><h3>Complete optional details</h3><span>Save now or come back later.</span></div>
          <div class="form-grid">
            <div class="field full"><label for="profile-resident-email">Resident portal email</label><input id="profile-resident-email" name="email" type="email" autocomplete="email" maxlength="254" value="${escapeHTML(resident.email || '')}" placeholder="resident@example.com"><div class="field-help">Used for resident password sign-in and email-code setup or recovery. Leave blank to disable resident portal access.</div></div>
            <div class="field"><label for="profile-family-member-name">Family member name</label><input id="profile-family-member-name" name="family_member_name" maxlength="80" value="${escapeHTML(resident.family_member_name || '')}" placeholder="Full name"></div>
            <div class="field"><label for="profile-emergency-contact">Family member contact number</label><input id="profile-emergency-contact" name="emergency_contact" type="tel" inputmode="tel" minlength="10" maxlength="20" value="${escapeHTML(resident.emergency_contact || '')}" placeholder="Optional"></div>
            <div class="field"><label for="profile-emergency-relationship">Relationship to guest</label><select id="profile-emergency-relationship" name="emergency_contact_relationship">${familyRelationshipOptions(resident.emergency_contact_relationship || '')}</select></div>
            ${aadhaarField}
            <div class="field"><label for="profile-purpose">Purpose of stay</label><select id="profile-purpose" name="purpose_of_stay"><option value=""${purposeCategory ? '' : ' selected'}>Not provided</option><option value="Work"${purposeCategory === 'Work' ? ' selected' : ''}>Work</option><option value="Studies"${purposeCategory === 'Studies' ? ' selected' : ''}>Studies</option><option value="Other"${purposeCategory === 'Other' ? ' selected' : ''}>Other</option></select></div>
            <div class="field" data-profile-other-field${purposeCategory === 'Other' ? '' : ' hidden'}><label for="profile-purpose-other">Please describe</label><input id="profile-purpose-other" name="purpose_other" maxlength="120" value="${escapeHTML(otherPurpose?.[1] || '')}" placeholder="Briefly describe your purpose"></div>
            <div class="field full"><label for="profile-office-address">Workplace/college address</label><input id="profile-office-address" name="office_address" maxlength="300" value="${escapeHTML(resident.office_address || '')}" placeholder="Optional"></div>
          </div>
          <div class="resident-profile-actions"><span class="field-help" data-profile-status role="status"></span><button class="secondary-button" type="submit">Save details</button></div>
        </form>`;
    const profileForm = residentProfileFormContainer.querySelector('[data-resident-profile]');
    if (profileForm) {
      const profileEmergency = profileForm.elements.namedItem('emergency_contact');
      const profileRelationship = profileForm.elements.namedItem('emergency_contact_relationship');
      const profilePurpose = profileForm.elements.namedItem('purpose_of_stay');
      const profilePurposeOther = profileForm.elements.namedItem('purpose_other');
      const profilePurposeOtherField = profileForm.querySelector('[data-profile-other-field]');
      profileRelationship.required = Boolean(profileEmergency.value.trim());
      profileEmergency.addEventListener('input', () => {
        profileRelationship.required = Boolean(profileEmergency.value.trim());
      });
      profilePurpose.addEventListener('change', () => {
        const hasOtherPurpose = profilePurpose.value === 'Other';
        profilePurposeOtherField.hidden = !hasOtherPurpose;
        profilePurposeOther.required = hasOtherPurpose;
        if (!hasOtherPurpose) profilePurposeOther.value = '';
      });
      profilePurposeOther.required = profilePurpose.value === 'Other';
    }
    const storedKinds = new Set((resident.documents || []).map(document => document.kind));
    const missingDocuments = [
      ['person_photo', 'Person photo'],
      ['aadhaar_photo', 'Aadhaar document'],
    ].filter(([kind]) => !storedKinds.has(kind));
    residentDocumentUploads.innerHTML = resident.checked_out_at
      ? '<p class="field-help">This resident has checked out. Record changes and document uploads are no longer available.</p>'
      : missingDocuments.length
        ? `<p class="field-help">Add missing resident photos later. Uploads are encrypted in the configured private document storage.</p>${missingDocuments.map(([kind, label]) => `
          <form class="resident-document-upload" data-resident-document-upload data-resident-id="${escapeHTML(resident.id)}">
            <input type="hidden" name="kind" value="${kind}">
            <div class="field"><label>${label}<input type="file" name="document" accept="${kind === 'aadhaar_photo' ? 'application/pdf,' : ''}image/jpeg,image/png,image/webp" required></label><div class="field-help">JPEG, PNG, or WebP up to 10 MB${kind === 'aadhaar_photo' ? ', or PDF up to 10 MB' : ''}. Images are quality-checked locally; PDFs are unchanged.</div><span class="field-help upload-size-warning" data-upload-size-warning role="alert" hidden></span></div>
            <button class="secondary-button" type="submit">Upload ${label.toLowerCase()}</button>
            <span class="field-help" data-upload-status role="status"></span>
          </form>`).join('')}`
        : '<p class="field-help">All resident photos are stored.</p>';
    residentDetailsModal.hidden = false;
    residentDetailsModal.querySelector('[data-close-resident-details]').focus();
  }

  function closeResidentDetailsModal() {
    residentDetailsModal.hidden = true;
    residentDetailsContent.innerHTML = '';
    delete residentDetailsContent.dataset.residentId;
    residentProfileActionsContainer.innerHTML = '';
    residentProfileFormContainer.innerHTML = '';
  }

  async function refreshResidentProfileIfOpen(residentId) {
    if (residentDetailsModal.hidden || residentDetailsContent.dataset.residentId !== residentId) return null;
    try {
      const details = await apiRequest(`/api/residents/${encodeURIComponent(residentId)}`);
      if (residentDetailsContent.dataset.residentId === residentId) renderResidentDetails(details);
      return null;
    } catch (error) {
      return error.message;
    }
  }

  function residentRows(searchValue = '') {
    const filtered = state.residents;
    if (!filtered.length) {
      return `<div class="table-empty">${searchValue.trim() ? 'No residents match your search.' : 'No active residents yet. Register a joiner to get started.'}</div>`;
    }
    return `<div class="table-scroll"><table><thead><tr><th>Name</th><th>Hostel / Floor / Room</th><th>Joining date</th><th>Next payment date</th></tr></thead><tbody>${filtered.map(resident => `<tr><td><button class="resident-name-button" type="button" title="Open resident profile" data-resident-details="${escapeHTML(resident.id)}">${escapeHTML(resident.name)}</button></td><td>${escapeHTML(resident.hostel_name)}<div class="resident-contact">${floorLabel(resident.floor_number)} · Room ${escapeHTML(resident.room)}</div></td><td>${escapeHTML(formatDate(resident.joining_date))}</td><td>${escapeHTML(formatDate(resident.payment_due_date))}</td></tr>`).join('')}</tbody></table></div>`;
  }

  function exitedResidentRows() {
    if (!state.exitedResidents.length) {
      return '<div class="table-empty">No exited residents match your search.</div>';
    }
    return `<div class="table-scroll"><table><thead><tr><th>Resident</th><th>Hostel / Floor / Room</th><th>Stayed from</th><th>Checked out</th><th>Payment</th><th>Documents</th></tr></thead><tbody>${state.exitedResidents.map(resident => `<tr><td><button class="resident-name-button" type="button" title="View exited resident details" data-resident-details="${escapeHTML(resident.id)}">${escapeHTML(resident.name)}</button><div class="resident-contact">${escapeHTML(resident.mobile)}${resident.aadhaar_last4 ? ` · Aadhaar ending ${escapeHTML(resident.aadhaar_last4)}` : ''}</div></td><td><span class="room-pill">${escapeHTML(resident.room)} · Bed ${resident.bed_number}</span><div class="resident-contact">${escapeHTML(resident.hostel_name)} · ${floorLabel(resident.floor_number)}</div></td><td>${escapeHTML(formatDate(resident.joining_date))}</td><td>${resident.checked_out_at ? escapeHTML(formatDate(resident.checked_out_at.slice(0, 10))) : '—'}</td><td>${resident.payment_status === 'unpaid' ? `<span class="payment-unpaid">${escapeHTML(formatCurrency(resident.amount_due_paise))} due</span>` : '<span class="payment-paid">Paid</span>'}</td><td>${residentDocuments(resident)}</td></tr>`).join('')}</tbody></table></div>`;
  }

  function renderPaymentHistory() {
    const container = $('#payment-history-table');
    if (!state.payments.length) {
      container.innerHTML = '<div class="table-empty">No payments have been recorded yet.</div>';
      return;
    }

    container.innerHTML = `<div class="table-scroll"><table><thead><tr><th>Transaction</th><th>Resident</th><th>Date</th><th>Room</th><th>Amount</th><th>Hostel</th></tr></thead><tbody>${state.payments.map(payment => {
      const residentName = payment.resident_id
        ? `<button class="resident-name-button" type="button" title="View full resident profile" data-resident-details="${escapeHTML(payment.resident_id)}">${escapeHTML(payment.name)}</button>`
        : `<span class="resident-name">${escapeHTML(payment.name)}</span><div class="resident-contact">Profile no longer available</div>`;
      const transaction = payment.entry_type === 'refund' ? 'Refund issued' : 'Payment received';
      return `<tr><td>${transaction}</td><td>${residentName}</td><td>${escapeHTML(formatDate(payment.payment_date))}</td><td><span class="room-pill">${escapeHTML(payment.room)} · Bed ${payment.bed_number}</span></td><td>${escapeHTML(formatCurrency(payment.amount_paise))}</td><td>${escapeHTML(payment.hostel_name)}</td></tr>`;
    }).join('')}</tbody></table></div>`;
  }

  function renderExitedResidents() {
    const pagination = state.exitedResidentPagination;
    $('#exited-resident-count').textContent = pagination.total
      ? `${pagination.total} exited resident${pagination.total === 1 ? '' : 's'}`
      : 'No exited resident records';
    $('#exited-resident-table').innerHTML = exitedResidentRows();
    const first = pagination.total ? pagination.offset + 1 : 0;
    const last = Math.min(pagination.offset + state.exitedResidents.length, pagination.total);
    $('#exited-resident-pagination').innerHTML = `<span>Showing ${first}–${last} of ${pagination.total} records</span><div class="resident-pagination-actions"><button class="secondary-button" type="button" data-exited-offset="${Math.max(0, pagination.offset - pagination.limit)}" ${pagination.has_previous ? '' : 'disabled'}>Previous</button><button class="secondary-button" type="button" data-exited-offset="${pagination.offset + pagination.limit}" ${pagination.has_next ? '' : 'disabled'}>Next</button></div>`;
  }

  async function loadExitedResidents(offset = 0) {
    const params = new URLSearchParams({
      search: $('#exited-resident-search')?.value || '',
      limit: String(state.exitedResidentPagination.limit),
      offset: String(offset),
    });
    try {
      const page = await apiRequest(`/api/residents/checked-out?${params}`);
      state.exitedResidents = page.residents;
      state.exitedResidentPagination = page.pagination;
      renderExitedResidents();
    } catch (error) {
      showToast(error.message);
    }
  }

  function renderScheduledExits() {
    $('#scheduled-exit-count').textContent = scheduledExitPagination.total
      ? `${scheduledExitPagination.total} scheduled exit${scheduledExitPagination.total === 1 ? '' : 's'}`
      : 'No scheduled exits';
    $('#scheduled-exit-table').innerHTML = scheduledExitResidents.length
      ? `<div class="table-scroll"><table><thead><tr><th>Resident</th><th>Hostel / Floor / Room</th><th>Scheduled exit</th><th>Payment status</th></tr></thead><tbody>${scheduledExitResidents.map(resident => {
        const paymentStatus = resident.amount_due_paise > 0
          ? `Unpaid · ${formatCurrency(resident.amount_due_paise)} due`
          : resident.payment_status === 'paid' ? 'Paid' : 'No balance due';
        return `<tr><td><button class="resident-name-button" type="button" title="Open resident profile" data-resident-details="${escapeHTML(resident.id)}">${escapeHTML(resident.name)}</button></td><td>${escapeHTML(resident.hostel_name)}<div class="resident-contact">${floorLabel(resident.floor_number)} · Room ${escapeHTML(resident.room)}</div></td><td>${escapeHTML(formatDate(resident.planned_checkout_date))}</td><td>${escapeHTML(paymentStatus)}</td></tr>`;
      }).join('')}</tbody></table></div>`
      : '<div class="table-empty">No residents have a scheduled exit.</div>';
    const first = scheduledExitPagination.total ? scheduledExitPagination.offset + 1 : 0;
    const last = Math.min(scheduledExitPagination.offset + scheduledExitResidents.length, scheduledExitPagination.total);
    $('#scheduled-exit-pagination').innerHTML = `<span>Showing ${first}–${last} of ${scheduledExitPagination.total} residents</span><div class="resident-pagination-actions"><button class="secondary-button" type="button" data-scheduled-exit-offset="${Math.max(0, scheduledExitPagination.offset - scheduledExitPagination.limit)}" ${scheduledExitPagination.has_previous ? '' : 'disabled'}>Previous</button><button class="secondary-button" type="button" data-scheduled-exit-offset="${scheduledExitPagination.offset + scheduledExitPagination.limit}" ${scheduledExitPagination.has_next ? '' : 'disabled'}>Next</button></div>`;
  }

  async function loadScheduledExits(offset = 0) {
    const params = new URLSearchParams({
      limit: String(scheduledExitPagination.limit),
      offset: String(offset),
    });
    try {
      const page = await apiRequest(`/api/scheduled-exits?${params}`);
      scheduledExitResidents = page.residents;
      scheduledExitPagination = page.pagination;
      renderScheduledExits();
    } catch (error) {
      showToast(error.message);
    }
  }

  async function refreshScheduledExitsIfVisible() {
    if (!$('#scheduled-exits-view').hidden) {
      await loadScheduledExits(scheduledExitPagination.offset);
    }
  }

  function renderResidents() {
    const total = state.residentPagination.total;
    const searchValue = $('#resident-search-all').value.trim();
    let countText;
    if (searchValue) {
      countText = total
        ? `${total} matching active resident${total === 1 ? '' : 's'}`
        : 'No active residents match your search';
    } else {
      countText = `${total} active resident${total === 1 ? '' : 's'}`;
    }
    $('#resident-count').textContent = total ? countText : 'No active residents';
    $('#resident-count-all').textContent = total ? countText : 'No active residents';
    const reminderCount = state.summary.reminder_eligible_count;
    const reminderButton = $('#send-payment-reminders');
    reminderButton.disabled = !state.whatsappBroadcastStatus?.payment_reminders_ready || reminderCount === 0;
    reminderButton.textContent = `Send reminders (${reminderCount})`;
    reminderButton.title = state.whatsappBroadcastStatus?.payment_reminders_reason || 'Only unpaid residents who opted in to WhatsApp are included.';
    $('#resident-table').innerHTML = total === 0 && !searchValue
      ? '<div class="dashboard-empty"><div><strong>Your hostel is ready for its first resident.</strong><span>Register a resident and choose an available bed to start tracking occupancy and payments.</span></div><button class="primary-button open-join" type="button">Register first resident</button></div>'
      : residentRows(searchValue);
    $('#resident-table-all').innerHTML = residentRows(searchValue);
    const { limit, offset } = state.residentPagination;
    const first = total ? offset + 1 : 0;
    const last = Math.min(offset + state.residents.length, total);
    $('#resident-pagination').innerHTML = `<span>Showing ${first}–${last} of ${total} residents</span><div class="resident-pagination-actions"><button class="secondary-button" type="button" data-resident-offset="${Math.max(0, offset - limit)}" ${offset === 0 ? 'disabled' : ''}>Previous</button><button class="secondary-button" type="button" data-resident-offset="${offset + limit}" ${offset + state.residents.length >= total ? 'disabled' : ''}>Next</button></div>`;
  }

  function newRosterRow(fields = {}) {
    return {
      name: fields.name || '',
      room_number: fields.room_number || '',
      mobile: fields.mobile || '',
      payment_due_date: fields.payment_due_date || '',
      emergency_contact: fields.emergency_contact || '',
      whatsapp_opt_in: fields.whatsapp_opt_in === true,
    };
  }

  function renderRosterImport() {
    const section = $('#roster-import-section');
    const layoutLocked = ownerLayoutNeedsSetup();
    section.hidden = state.user?.role !== 'admin' || layoutLocked || !state.hostels.length;
    if (section.hidden) return;

    const tools = section.querySelector('.registration-tools');
    tools.hidden = false;
    const select = $('#roster-import-hostel');
    const previousHostel = select.value;
    if (previousHostel && !state.hostels.some(hostel => hostel.id === previousHostel)) {
      rosterImportRows = [];
      $('#roster-import-review').hidden = true;
    }
    select.innerHTML = state.hostels
      .map(hostel => `<option value="${escapeHTML(hostel.id)}">${escapeHTML(hostel.name)}</option>`)
      .join('');
    if (state.hostels.some(hostel => hostel.id === previousHostel)) select.value = previousHostel;
    updateRosterImportStatus();
    updateRosterAssignments();
  }

  function updateRosterImportStatus() {
    const hostel = state.hostels.find(item => item.id === $('#roster-import-hostel').value);
    if (!hostel) return;
    const previousBatches = Number(hostel.roster_import_count || 0);
    const batchStatus = previousBatches
      ? `${previousBatches} roster batch${previousBatches === 1 ? '' : 'es'} already imported. `
      : 'No previous roster batches. ';
    $('#roster-import-status').textContent = `${batchStatus}Choose a photo to read it on this device, or add rows manually. Duplicate mobile numbers and unavailable beds are blocked.`;
  }

  function renderRosterRows() {
    const tbody = $('#roster-import-rows');
    tbody.innerHTML = rosterImportRows.map((row, index) => `
      <tr data-roster-row="${index}">
        <td><input data-roster-field="name" aria-label="Row ${index + 1} resident name" maxlength="80" value="${escapeHTML(row.name)}"></td>
        <td><input data-roster-field="room_number" aria-label="Row ${index + 1} room number" maxlength="20" value="${escapeHTML(row.room_number)}"></td>
        <td><input data-roster-field="mobile" aria-label="Row ${index + 1} mobile number" type="tel" inputmode="tel" maxlength="20" value="${escapeHTML(row.mobile)}"></td>
        <td><input data-roster-field="payment_due_date" aria-label="Row ${index + 1} next payment date" type="date" value="${escapeHTML(row.payment_due_date)}"></td>
        <td><input data-roster-field="emergency_contact" aria-label="Row ${index + 1} emergency contact number (optional)" type="tel" inputmode="tel" maxlength="20" value="${escapeHTML(row.emergency_contact)}"></td>
        <td><label class="roster-consent"><input data-roster-field="whatsapp_opt_in" aria-label="Row ${index + 1} has explicitly consented to WhatsApp updates" type="checkbox" ${row.whatsapp_opt_in ? 'checked' : ''}><span>Consent confirmed</span></label></td>
        <td class="roster-row-preview" data-roster-preview="${index}"></td>
        <td><button class="roster-remove-row" type="button" data-roster-remove="${index}" aria-label="Remove row ${index + 1}">Remove</button></td>
      </tr>
    `).join('');
    $('#roster-import-review').hidden = false;
    updateRosterAssignments();
  }

  function normalizedRosterMobile(value) {
    const digits = String(value || '').replace(/\D/g, '');
    if (/^[6-9]\d{9}$/.test(digits)) return `+91${digits}`;
    if (/^0[6-9]\d{9}$/.test(digits)) return `+91${digits.slice(1)}`;
    if (/^91[6-9]\d{9}$/.test(digits)) return `+${digits}`;
    if (digits.length >= 10 && digits.length <= 15) return `+${digits}`;
    return '';
  }

  function updateRosterAssignments() {
    const hostelId = $('#roster-import-hostel').value;
    const allocatedBeds = new Map();
    const seenMobiles = new Set();
    const existingMobiles = new Set(state.residents
      .filter(resident => resident.hostel_id === hostelId)
      .map(resident => normalizedRosterMobile(resident.mobile)));
    let allValid = rosterImportRows.length > 0;

    rosterImportRows.forEach((row, index) => {
      const errors = [];
      if (!row.name.trim()) errors.push('Name required');
      const mobile = normalizedRosterMobile(row.mobile);
      if (!mobile) errors.push('Valid mobile required');
      else if (existingMobiles.has(mobile) || seenMobiles.has(mobile)) errors.push('Duplicate mobile');
      if (mobile) seenMobiles.add(mobile);
      if (row.emergency_contact.trim() && !normalizedRosterMobile(row.emergency_contact)) {
        errors.push('Enter a valid emergency contact or leave it blank');
      }
      if (!row.payment_due_date) errors.push('Next payment date required');

      const matchingRooms = state.rooms.filter(room =>
        room.hostel_id === hostelId && room.room_number.toLowerCase() === row.room_number.trim().toLowerCase());
      let assignment = null;
      if (!row.room_number.trim()) errors.push('Room required');
      else if (!matchingRooms.length) errors.push('Room not found in this hostel');
      else if (matchingRooms.length > 1) errors.push('Room number is ambiguous across floors');
      else {
        const room = matchingRooms[0];
        if (room.reserved) errors.push('Room is reserved for a visit');
        else {
          const used = allocatedBeds.get(room.id) || new Set();
          const bed = room.beds.find(item => !item.occupied && !item.reserved && !used.has(item.number));
          if (!bed) errors.push('No available bed in this room');
          else {
            used.add(bed.number);
            allocatedBeds.set(room.id, used);
            assignment = { room, bed: bed.number };
          }
        }
      }

      const preview = document.querySelector(`[data-roster-preview="${index}"]`);
      if (preview) {
        preview.classList.toggle('roster-row-invalid', errors.length > 0);
        preview.classList.toggle('roster-row-valid', errors.length === 0);
        preview.textContent = errors.length
          ? errors.join('; ')
          : `Room ${assignment.room.room_number} · ${floorLabel(assignment.room.floor_number)} · Bed ${assignment.bed}`;
      }
      if (errors.length) allValid = false;
    });

    const confirmButton = $('#confirm-roster-import');
    confirmButton.disabled = !allValid;
  }

  function parseRosterText(text) {
    const parsedRows = [];
    for (const sourceLine of text.split(/\r?\n/)) {
      const line = sourceLine.trim();
      if (!line) continue;
      const phoneMatches = [...line.matchAll(/(?:\+?91[\s.-]*)?(?:0[6-9]\d{9}|[6-9]\d(?:[\s().-]?\d){8})/g)];
      const emergencyLabelIndex = line.search(/\b(?:emergency|guardian)\b/i);
      const mobileLabelIndex = line.search(/\b(?:whatsapp|mobile|phone)\b/i);
      const closestPhoneIndex = labelIndex => phoneMatches.reduce((closest, match, index) =>
        Math.abs(match.index - labelIndex) < Math.abs(phoneMatches[closest].index - labelIndex) ? index : closest, 0);
      let emergencyPhoneIndex = phoneMatches.length > 1 ? 1 : -1;
      if (emergencyLabelIndex >= 0 && phoneMatches.length) emergencyPhoneIndex = closestPhoneIndex(emergencyLabelIndex);
      const mobileCandidates = phoneMatches.map((_, index) => index).filter(index => index !== emergencyPhoneIndex);
      const mobilePhoneIndex = mobileLabelIndex >= 0 && mobileCandidates.length
        ? mobileCandidates.reduce((closest, index) =>
          Math.abs(phoneMatches[index].index - mobileLabelIndex) < Math.abs(phoneMatches[closest].index - mobileLabelIndex)
            ? index
            : closest, mobileCandidates[0])
        : (mobileCandidates[0] ?? -1);
      const mobile = mobilePhoneIndex >= 0 ? phoneMatches[mobilePhoneIndex][0].replace(/\D/g, '') : '';
      const emergencyContact = emergencyPhoneIndex >= 0 ? phoneMatches[emergencyPhoneIndex][0].replace(/\D/g, '') : '';

      const dateMatch = line.match(/\b(?:([0-3]?\d)[/.-]([01]?\d)[/.-](\d{2,4})|(\d{4})[/.-]([01]?\d)[/.-]([0-3]?\d))\b/);
      let paymentDueDate = '';
      if (dateMatch) {
        const year = Number(dateMatch[4] || dateMatch[3]);
        const month = Number(dateMatch[5] || dateMatch[2]);
        const day = Number(dateMatch[6] || dateMatch[1]);
        const fullYear = year < 100 ? 2000 + year : year;
        const checkedDate = new Date(Date.UTC(fullYear, month - 1, day));
        if (checkedDate.getUTCFullYear() === fullYear
          && checkedDate.getUTCMonth() === month - 1
          && checkedDate.getUTCDate() === day) {
          paymentDueDate = `${fullYear}-${String(month).padStart(2, '0')}-${String(day).padStart(2, '0')}`;
        }
      }

      let roomSource = line;
      for (const phoneMatch of phoneMatches) roomSource = roomSource.replace(phoneMatch[0], ' ');
      if (dateMatch) roomSource = roomSource.replace(dateMatch[0], ' ');
      const labeledRoomMatch = roomSource.match(/\b(?:room|rm)\s*[:#-]?\s*([A-Za-z0-9][A-Za-z0-9._-]*)/i);
      const roomMatch = labeledRoomMatch || roomSource.match(/\b\d{2,4}[A-Za-z]?\b/);
      const roomNumber = labeledRoomMatch ? labeledRoomMatch[1] : (roomMatch ? roomMatch[0] : '');
      if (!mobile && !emergencyContact && !paymentDueDate && !/\d/.test(line)) continue;
      let name = line;
      for (const phoneMatch of phoneMatches) name = name.replace(phoneMatch[0], ' ');
      if (dateMatch) name = name.replace(dateMatch[0], ' ');
      if (labeledRoomMatch) name = name.replace(labeledRoomMatch[0], ' ');
      else if (roomMatch) name = name.replace(roomMatch[0], ' ');
      name = name
        .replace(/\b(?:whatsapp|mobile|phone|emergency|guardian|payment|due|date|room|rm|contact)\b/gi, ' ')
        .replace(/^\s*\d{1,2}\s+/, '')
        .replace(/[|,;]+/g, ' ')
        .replace(/\s+/g, ' ')
        .trim();
      parsedRows.push(newRosterRow({
        name,
        room_number: roomNumber,
        mobile,
        payment_due_date: paymentDueDate,
        emergency_contact: emergencyContact,
      }));
    }
    return parsedRows;
  }

  function loadTesseract() {
    if (window.Tesseract) return Promise.resolve(window.Tesseract);
    if (!tesseractScriptPromise) {
      tesseractScriptPromise = new Promise((resolve, reject) => {
        const script = document.createElement('script');
        script.src = 'https://cdn.jsdelivr.net/npm/tesseract.js@7.0.0/dist/tesseract.min.js';
        script.integrity = 'sha384-2BQ3U3OdKOb0Uczxqr41I9UvZkzr4V9Hv8uSzMMZAlmhsFClvdZX5wi5fDCzG+tM';
        script.crossOrigin = 'anonymous';
        script.onload = () => window.Tesseract
          ? resolve(window.Tesseract)
          : reject(new Error('The on-device OCR library did not load.'));
        script.onerror = () => {
          tesseractScriptPromise = null;
          reject(new Error('Could not download the OCR library. Check your connection and try again.'));
        };
        document.head.appendChild(script);
      });
    }
    return tesseractScriptPromise;
  }

  async function readRosterImage() {
    const file = $('#roster-import-image').files[0];
    if (!file) {
      $('#roster-import-status').textContent = 'Choose a roster image first, or add rows manually.';
      return;
    }
    if (!['image/jpeg', 'image/png', 'image/webp'].includes(file.type)) {
      $('#roster-import-status').textContent = 'Choose a JPEG, PNG, or WebP scan, or add rows manually.';
      return;
    }
    if (file.size > 5 * 1024 * 1024) {
      $('#roster-import-status').textContent = 'Choose an image no larger than 5 MB, or add rows manually.';
      return;
    }
    const upload = $('#roster-import-image');
    upload.disabled = true;
    $('#roster-import-status').textContent = 'Loading on-device OCR. The selected image stays in this browser.';
    let worker;
    try {
      const tesseract = await loadTesseract();
      worker = await tesseract.createWorker('eng', 1, {
        workerPath: 'https://cdn.jsdelivr.net/npm/tesseract.js@7.0.0/dist/worker.min.js',
        corePath: 'https://cdn.jsdelivr.net/npm/tesseract.js-core@7.0.0/',
        langPath: 'https://tessdata.projectnaptha.com/4.0.0',
        logger: message => {
          if (message.status === 'recognizing text') {
            $('#roster-import-status').textContent = `Reading the image on this device (${Math.round(message.progress * 100)}%).`;
          }
        },
      });
      const result = await worker.recognize(file);
      const recognizedText = result.data.text;
      rosterImportRows = parseRosterText(recognizedText);
      result.data.text = '';
      if (!rosterImportRows.length) rosterImportRows = [newRosterRow()];
      renderRosterRows();
      $('#roster-import-status').textContent = 'OCR finished locally. Review and correct every row; no scan or raw OCR text was uploaded.';
      $('#roster-import-image').value = '';
    } catch (error) {
      $('#roster-import-status').textContent = `${error.message} You can add the rows manually; the image was not uploaded.`;
      upload.value = '';
    } finally {
      if (worker) await worker.terminate();
      upload.disabled = false;
    }
  }

  function renderWhatsAppBroadcast() {
    const hostelSelect = $('#whatsapp-broadcast-hostel');
    const previousHostel = hostelSelect.value;
    hostelSelect.innerHTML = state.hostels.length
      ? state.hostels.map(hostel => `<option value="${escapeHTML(hostel.id)}">${escapeHTML(hostel.name)}</option>`).join('')
      : '<option value="">No active hostels</option>';
    if (state.hostels.some(hostel => hostel.id === previousHostel)) hostelSelect.value = previousHostel;

    const eligibleCount = state.summary.whatsapp_opt_in_by_hostel[hostelSelect.value] || 0;
    $('#whatsapp-broadcast-count').textContent = `${eligibleCount} opted-in guest${eligibleCount === 1 ? '' : 's'}`;
    $('#whatsapp-broadcast-status').textContent = state.whatsappBroadcastStatus?.reason
      || 'Could not verify WhatsApp broadcast setup.';
    $('#send-whatsapp-broadcast').disabled = !state.whatsappBroadcastStatus?.ready
      || !hostelSelect.value
      || eligibleCount === 0
      || !$('#whatsapp-broadcast-message').value.trim();
  }

  function renderMonthlyReportSettings() {
    const select = $('#monthly-report-hostel');
    const reportSettings = state.monthlyReportSettings;
    if (!select || !reportSettings) return;
    const previousHostel = select.value;
    const hostels = reportSettings.hostels || [];
    select.innerHTML = hostels
      .map(hostel => `<option value="${escapeHTML(hostel.id)}">${escapeHTML(hostel.name)}</option>`)
      .join('');
    if (hostels.some(hostel => hostel.id === previousHostel)) select.value = previousHostel;
    const selected = hostels.find(hostel => hostel.id === select.value);
    $('#monthly-report-emails').value = selected?.email_recipients || '';
    $('#monthly-report-whatsapp').value = selected?.whatsapp_number || '';
    const blockers = [];
    if (!reportSettings.email_ready) blockers.push('Configure SMTP email delivery.');
    if (!reportSettings.whatsapp_template_ready) {
      blockers.push('WhatsApp Excel delivery needs Meta credentials and an approved document-header template configured with WHATSAPP_MONTHLY_REPORT_TEMPLATE and WHATSAPP_MONTHLY_REPORT_LANGUAGE.');
    }
    const latestDeliveries = (reportSettings.latest_deliveries || [])
      .filter(delivery => delivery.hostel_id === select.value);
    const deliverySummary = latestDeliveries.map(delivery => {
      const stateLabel = delivery.status === 'sent' ? 'sent' : `${delivery.status}: ${delivery.error_message || 'see delivery log'}`;
      return `${delivery.channel} ${delivery.report_month}/${delivery.report_year} ${stateLabel}`;
    });
    $('#monthly-report-delivery-status').textContent = [
      blockers.length ? blockers.join(' ') : 'Email and WhatsApp attachment delivery are configured.',
      ...deliverySummary,
    ].join(' ');
    $('#save-monthly-report-settings').disabled = !hostels.length;
    $('#download-annual-report').disabled = !hostels.length;
  }

  let savedHostelTerms = '';
  let loadedHostelTermsId = '';

  function renderHostelTerms() {
    const select = $('#hostel-terms-hostel');
    const previousHostel = select.value;
    select.innerHTML = state.hostels.length
      ? state.hostels.map(hostel => `<option value="${escapeHTML(hostel.id)}">${escapeHTML(hostel.name)}</option>`).join('')
      : '<option value="">No active hostels</option>';
    if (state.hostels.some(hostel => hostel.id === previousHostel)) select.value = previousHostel;
    select.disabled = !state.hostels.length;
    $('#hostel-terms-text').disabled = !state.hostels.length;
    $('#save-hostel-terms').disabled = !state.hostels.length;
    if (!state.hostels.length) {
      $('#hostel-terms-text').value = '';
      $('#hostel-terms-status').textContent = 'Add an active hostel before editing its rules.';
      savedHostelTerms = '';
    }
  }

  async function loadHostelTerms(hostelId) {
    const textarea = $('#hostel-terms-text');
    const status = $('#hostel-terms-status');
    if (!hostelId) return;
    textarea.disabled = true;
    $('#save-hostel-terms').disabled = true;
    status.textContent = 'Loading rules…';
    try {
      const terms = await apiRequest(`/api/hostels/${encodeURIComponent(hostelId)}/terms`);
      textarea.value = terms.terms_text;
      savedHostelTerms = terms.terms_text;
      loadedHostelTermsId = hostelId;
      status.textContent = `Current version: ${terms.terms_version}. Changes apply to future registration submissions.`;
    } catch (error) {
      status.textContent = error.message;
    } finally {
      textarea.disabled = false;
      $('#save-hostel-terms').disabled = false;
    }
  }

  function renderActivity() {
    const isExit = state.activityType === 'exit';
    const icon = isExit
      ? '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M5 12h14" stroke-linecap="round"/></svg>'
      : '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M12 5v14M5 12h14" stroke-linecap="round"/></svg>';
    const items = state.activity.filter(item => item.type === state.activityType);
    const pagination = state.activityPagination;
    const pageStart = pagination.total ? pagination.offset + 1 : 0;
    const pageEnd = Math.min(pagination.offset + items.length, pagination.total);
    document.querySelectorAll('[data-activity-type]').forEach(button => {
      const active = button.dataset.activityType === state.activityType;
      button.classList.toggle('active', active);
      button.setAttribute('aria-selected', String(active));
    });
    $('#activity-list').innerHTML = items.length
      ? items.map(item => `<article class="activity"><div class="activity-icon ${isExit ? 'exit' : ''}">${icon}</div><div><div class="activity-text"><strong>${escapeHTML(item.name)}</strong> ${isExit ? 'checked out of' : 'checked in to'} <strong>${escapeHTML(item.hostel_name ? `${item.hostel_name} · ${floorLabel(item.floor_number)} · ` : '')}Room ${escapeHTML(item.room)}${item.bed_number ? ` · Bed ${item.bed_number}` : ''}</strong></div><div class="activity-time">${escapeHTML(new Intl.DateTimeFormat('en-IN', { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(item.time)))}</div></div></article>`).join('')
      : `<div class="empty-activity">No ${isExit ? 'check-outs' : 'check-ins'} yet.</div>`;
    $('#activity-pagination-summary').textContent = pagination.total
      ? `Showing ${pageStart}-${pageEnd} of ${pagination.total}`
      : 'No activity';
    $('#activity-prev').disabled = !pagination.has_previous;
    $('#activity-next').disabled = !pagination.has_next;
  }

  function renderOverviewInsights() {
    const summary = state.summary || {};
    const capacity = Math.max(0, Number(summary.capacity) || 0);
    const occupied = Math.max(0, Number(summary.occupied) || 0);
    const available = Math.max(0, Number(summary.available) || 0);
    const reserved = Math.max(0, capacity - occupied - available);
    const occupancyPercent = capacity ? Math.min(100, Math.round(occupied / capacity * 100)) : 0;
    const meter = $('#occupancy-meter');
    $('#occupancy-count').textContent = capacity
      ? `${occupied} of ${capacity} beds occupied`
      : 'Room setup needed before occupancy can be tracked.';
    $('#occupancy-percent').textContent = `${occupancyPercent}%`;
    $('#occupancy-breakdown').textContent = capacity
      ? `${available} available · ${reserved} reserved`
      : 'Add floors, rooms, and beds to get started.';
    meter.setAttribute('aria-valuenow', String(occupancyPercent));
    meter.setAttribute('aria-valuetext', capacity
      ? `${occupied} of ${capacity} beds occupied`
      : 'Room setup needed');
    $('#occupancy-fill').style.width = `${occupancyPercent}%`;

    const items = [];
    if (!capacity) {
      items.push({
        count: 'Setup',
        title: 'Finish your room layout',
        detail: 'Add floors, rooms, and beds before check-in.',
        action: 'Set up rooms',
        view: 'rooms',
      });
    }

    const pendingApplications = state.registrations?.applications?.length || 0;
    if (pendingApplications) {
      items.push({
        count: pendingApplications,
        title: `${pendingApplications} resident application${pendingApplications === 1 ? '' : 's'} to review`,
        detail: 'Check the details and assign an available bed.',
        action: 'Review applications',
        view: 'registrations',
      });
    }

    const pendingVisits = state.bookings?.length || 0;
    if (pendingVisits) {
      items.push({
        count: pendingVisits,
        title: `${pendingVisits} visit request${pendingVisits === 1 ? '' : 's'} pending`,
        detail: 'Review upcoming hostel visits.',
        action: 'Review visits',
        view: 'bookings',
      });
    }

    const unpaidCount = Math.max(0, Number(summary.unpaid_count) || 0);
    if (unpaidCount) {
      const outstanding = Number(summary.outstanding_paise) || 0;
      items.push({
        count: unpaidCount,
        title: `${unpaidCount} resident payment record${unpaidCount === 1 ? '' : 's'} to review`,
        detail: outstanding > 0
          ? `${formatCurrency(outstanding)} outstanding.`
          : 'Check balances for residents marked unpaid.',
        action: 'Review residents',
        view: 'residents',
      });
    }

    $('#attention-summary').textContent = items.length
      ? `${items.length} item${items.length === 1 ? '' : 's'} need${items.length === 1 ? 's' : ''} review`
      : 'No pending items right now.';
    $('#attention-list').innerHTML = items.length
      ? items.map(item => `<button class="attention-item" type="button" data-goto="${item.view}"><span class="attention-count">${escapeHTML(item.count)}</span><span class="attention-copy"><strong>${escapeHTML(item.title)}</strong><span>${escapeHTML(item.detail)}</span><span class="attention-action">${escapeHTML(item.action)} <span aria-hidden="true">→</span></span></span></button>`).join('')
      : '<div class="attention-empty"><span class="attention-check" aria-hidden="true">✓</span><div><strong>You’re all caught up</strong><span>New items needing action will appear here.</span></div></div>';
  }

  function renderBookings() {
    const bookings = state.bookings || [];
    $('#pending-visits-label').textContent = `Visit requests (${bookings.length})`;
    $('#booking-count').textContent = bookings.length
      ? `${bookings.length} visit${bookings.length === 1 ? '' : 's'} awaiting confirmation`
      : 'No pending visits';
    $('#booking-list').innerHTML = bookings.length
      ? bookings.map(booking => `<article class="booking-card ${state.newBookingIds.has(booking.id) ? 'booking-card-new' : ''}"><div><div class="booking-name">${escapeHTML(booking.student_name)}</div><div class="booking-meta">${escapeHTML(booking.phone)} · ${escapeHTML(booking.hostel_name)} · ${floorLabel(booking.floor_number)}<br>Room ${escapeHTML(booking.room_number)} · ${booking.sharing_needed || 'Any'} sharing · Visit ${escapeHTML(booking.visit_time)}${booking.monthly_rent_paise ? ` · ${escapeHTML(formatCurrency(booking.monthly_rent_paise))}/month` : ''}</div></div><div class="booking-actions"><button class="booking-confirm" type="button" data-confirm-booking="${escapeHTML(booking.id)}">Confirm</button><button class="booking-cancel" type="button" data-cancel-booking="${escapeHTML(booking.id)}">Cancel</button></div></article>`).join('')
      : '<div class="table-empty">No pending visits.</div>';
  }

  function updateRegistrationAmountDue(form) {
    const amountInput = form.querySelector('[data-registration-amount-due]');
    if (form.querySelector('[data-registration-payment]').value !== 'unpaid') return;
    if (amountInput.dataset.rateDefault === 'false') return;
    amountInput.value = form.querySelector('[data-registration-monthly-rent]').value;
  }

  function renderRegistrationWorkspace() {
    const workspace = state.registrations;
    const hostelSelect = $('#registration-hostel-select');
    const previousHostel = hostelSelect.value;
    hostelSelect.innerHTML = state.hostels.length
      ? state.hostels.map(hostel => `<option value="${escapeHTML(hostel.id)}">${escapeHTML(hostel.name)}</option>`).join('')
      : '<option value="">No active hostels</option>';
    if (state.hostels.some(hostel => hostel.id === previousHostel)) hostelSelect.value = previousHostel;
    const configurationMessage = $('#registration-whatsapp-status');
    const whatsappReady = !workspace || workspace.whatsapp_ready !== false;
    configurationMessage.hidden = !workspace || whatsappReady;
    if (workspace && !whatsappReady) {
      configurationMessage.textContent = workspace.whatsapp_configuration_message || 'Automatic WhatsApp sending is not configured.';
    }
    $('#create-registration-invite').disabled = !state.hostels.length || (workspace && !whatsappReady);
    if (!workspace) return;

    const now = Date.now();
    $('#registration-invite-list').innerHTML = workspace.invites.length
      ? workspace.invites.map(invite => {
        const active = !invite.used_at && !invite.revoked_at && Date.parse(invite.expires_at) > now;
        const status = invite.revoked_at ? 'Revoked' : invite.used_at ? 'Application submitted' : active ? 'Active' : 'Expired';
        return `<article class="registration-card"><div class="registration-card-head"><div><h3 class="registration-card-title">${escapeHTML(invite.hostel_name)}</h3><div class="registration-card-meta">Expires ${escapeHTML(formatDateTime(invite.expires_at))} · ${status}</div></div>${active ? `<button class="booking-cancel" type="button" data-revoke-registration-invite="${escapeHTML(invite.id)}">Revoke</button>` : ''}</div></article>`;
      }).join('')
      : '<div class="table-empty">No registration links created yet.</div>';

    const pending = workspace.applications;
    const nowDate = new Date();
    const today = new Date(nowDate.getTime() - nowDate.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
    $('#registration-application-count').textContent = pending.length
      ? `${pending.length} application${pending.length === 1 ? '' : 's'} awaiting approval`
      : 'No applications awaiting approval';
    $('#registration-application-list').innerHTML = pending.length
      ? pending.map(application => {
        const availableRooms = state.rooms.filter(room => room.hostel_id === application.hostel_id && room.available_beds > 0 && !room.reserved);
        const documents = application.documents.length
          ? application.documents.filter(document => document.kind !== 'person_photo').map(document => `<a class="document-link" href="${escapeHTML(document.url)}" download>Download Aadhaar document (${documentFormatLabel(document.media_type)})</a>`).join(' · ')
          : 'No Aadhaar document provided';
        const personPhoto = application.documents.find(document => document.kind === 'person_photo');
        const photoPreview = personPhoto
          ? `<a class="registration-photo-preview" href="${escapeHTML(personPhoto.preview_url)}" target="_blank" rel="noopener"><img src="${escapeHTML(personPhoto.preview_url)}" alt="Person photo uploaded by ${escapeHTML(application.name)}" loading="lazy"><span>Open full photo</span></a>`
          : '';
        const floorOptions = floorOptionsForRooms(availableRooms);
        const submitted = formatDate(application.submitted_at.slice(0, 10));
        const approveForm = availableRooms.length
            ? `<form data-registration-approval="${escapeHTML(application.id)}" data-hostel-id="${escapeHTML(application.hostel_id)}"><div class="registration-approval-grid"><div class="field"><label>Floor</label><select name="floor_id" data-registration-floor required><option value="" selected disabled>Choose a floor</option>${floorOptions}</select></div><div class="field"><label>Room</label><select name="room_id" data-registration-room required disabled><option value="" selected disabled>Choose a floor first</option></select></div><div class="field"><label>Bed</label><select name="bed_number" data-registration-bed required disabled><option value="" selected disabled>Choose a room first</option></select></div><div class="field"><label>Joining date</label><input name="joining_date" type="date" value="${today}" required></div><div class="field"><label>Agreed monthly rent (INR)</label><input name="monthly_rent" type="number" min="0" max="1000000" step="0.01" value="" data-registration-monthly-rent data-room-rate-default="true"><div class="field-help">Starts with the room rate; change it for this resident's recurring price.</div></div><div class="field"><label>Advance amount (INR)</label><input name="advance_amount" type="number" min="0" max="1000000" step="0.01" value="0"><div class="field-help">Recorded for reference; does not change the payment balance.</div></div><div class="field"><label>Refundable amount (INR)</label><input name="refundable_amount" type="number" min="0" max="1000000" step="0.01" value="0"><div class="field-help">Recorded for reference; does not process a refund.</div></div><div class="field"><label>Payment status</label><select name="payment_status" data-registration-payment required><option value="" selected disabled>Choose</option><option value="paid">Paid</option><option value="unpaid">Unpaid</option></select></div><div class="field" data-registration-amount-field hidden><label>Balance due (INR)</label><input name="amount_due" type="number" min="0.01" max="1000000" step="0.01" data-registration-amount-due data-rate-default="true"><div class="field-help">Defaults from the agreed monthly rent; adjust to the actual outstanding balance.</div></div></div><div class="registration-actions"><button class="primary-button" type="submit">Approve and check in</button></div></form>`
          : '<div class="registration-status">Add an available bed in this hostel before approving and assigning a room.</div>';
        const termsAccepted = application.terms_accepted_at
          ? `Accepted ${escapeHTML(formatDate(application.terms_accepted_at.slice(0, 10)))} (${escapeHTML(application.terms_version)})`
          : 'Not recorded';
        const familyContact = [
          application.family_member_name,
          application.emergency_contact_relationship,
          application.emergency_contact,
        ].filter(Boolean).map(escapeHTML).join(' · ');
        return `<article class="registration-card"><div class="registration-card-head"><div><h3 class="registration-card-title">${escapeHTML(application.name)}</h3><div class="registration-card-meta">${escapeHTML(application.mobile)}${application.aadhaar_last4 ? ` · Aadhaar ending ${escapeHTML(application.aadhaar_last4)}` : ''}${familyContact ? `<br>Family member: ${familyContact}` : ''}${application.purpose_of_stay ? `<br>Purpose of stay: ${escapeHTML(application.purpose_of_stay)}` : ''}${application.office_address ? `<br>Workplace/college address: ${escapeHTML(application.office_address)}` : ''}<br>${escapeHTML(application.hostel_name)} · Submitted ${escapeHTML(submitted)} · WhatsApp updates ${application.whatsapp_opt_in ? 'opted in' : 'not opted in'}<br>Rules &amp; regulations: ${termsAccepted}<br>${documents}</div></div>${photoPreview}</div>${approveForm}</article>`;
      }).join('')
      : '<div class="table-empty">No pending applications.</div>';
  }

  async function refreshRegistrationWorkspace() {
    state.registrations = await apiRequest('/api/registration-workspace');
    renderRegistrationWorkspace();
  }

  function renderQrHostels() {
    const select = $('#qr-hostel-select');
    const previous = select.value;
    select.innerHTML = state.hostels.length
      ? state.hostels.map(hostel => `<option value="${escapeHTML(hostel.id)}">${escapeHTML(hostel.name)}</option>`).join('')
      : '<option value="">No active hostels</option>';
    if (state.hostels.some(hostel => hostel.id === previous)) select.value = previous;
    $('#generate-qr').disabled = !state.hostels.length;
  }

  function renderPlatformLayout(hostelId = selectedPlatformHostelId) {
    const hostel = state.platform?.hostels.find(item => item.id === hostelId);
    if (!hostel) {
      $('#platform-hostel-structure').innerHTML = '<div class="table-empty">Register a client to set up its hostel layout.</div>';
      return;
    }
    selectedPlatformHostelId = hostel.id;
    if (platformSetupDraft.hostelId !== hostel.id && !hostel.floors.length) {
      platformSetupDraft = { hostelId: hostel.id, step: 1, rooms: [] };
    }
    if (platformSetupDraft.hostelId === hostel.id && platformSetupDraft.step >= 1 && platformSetupDraft.step <= 4) {
      renderPlatformSetupWizard(hostel);
      return;
    }
    const floorMarkup = hostel.floors.length
      ? hostel.floors.map(floor => {
        const rooms = floor.rooms.length
          ? `<div class="room-structure-grid">${floor.rooms.map(room => `<article class="room-structure-tile"><div class="room-tile-top"><div><div class="room-id">Room ${escapeHTML(room.room_number)}</div><div class="room-type">${room.share_count}-bed room${room.monthly_rent_paise ? ` · ${escapeHTML(formatCurrency(room.monthly_rent_paise))}/month` : ''}</div></div><span class="room-pill">${room.share_count} beds</span></div><div class="room-structure-actions"><button class="delete-room-button" type="button" data-platform-delete-room="${escapeHTML(room.id)}">Delete room</button></div></article>`).join('')}</div>`
          : '<div class="floor-empty">No rooms on this floor yet.</div>';
        return `<section class="floor-group"><div class="floor-head"><div><h3 class="floor-title">${escapeHTML(platformFloorLabel(floor, hostel.floors))}</h3><div class="section-subtitle">${floor.rooms.length} room${floor.rooms.length === 1 ? '' : 's'}</div></div><button class="delete-room-button" type="button" data-platform-delete-floor="${escapeHTML(floor.id)}">Delete floor</button></div>${rooms}<form class="structure-form" data-platform-room-form data-floor-id="${escapeHTML(floor.id)}"><div class="field room-number-field"><label>Room number</label><input name="room_number" required maxlength="20" placeholder="e.g. 105"></div><div class="field share-field"><label>Beds per room</label><select name="share_count" required><option value="1">1 bed</option><option value="2">2 beds</option><option value="3">3 beds</option><option value="4" selected>4 beds</option></select></div>${roomTypeControl(hostel, `platform-room-type-${floor.id}`)}<button class="primary-button" type="submit">Add room</button></form></section>`;
      }).join('')
      : '<div class="floor-group floor-empty">No floors yet. Add the first floor to define this hostel layout.</div>';
    const addFloor = hostel.floors.length < 99
      ? `<form class="structure-form" data-platform-floor-form data-hostel-id="${escapeHTML(hostel.id)}"><div class="field"><label>Floor number</label><input name="floor_number" type="number" min="1" max="99" required placeholder="e.g. 1"></div><button class="primary-button" type="submit">Add floor</button></form>`
      : '';
    $('#platform-hostel-structure').innerHTML = `<article class="hostel-card"><header class="hostel-card-head"><div><h2 class="hostel-card-title">Hostel setup</h2><div class="hostel-card-meta">${hostel.floors.length} floor${hostel.floors.length === 1 ? '' : 's'} · ${hostel.floors.reduce((total, floor) => total + floor.rooms.length, 0)} rooms · ${hostel.ac_type === 'ac' ? 'AC' : 'AC + Non AC'}</div>${hostelDetailsMarkup(hostel)}</div></header>${floorMarkup}<section class="floor-group">${addFloor}</section></article>`;
  }

  function renderPlatformSetupWizard(hostel, ownerMode = false) {
    const steps = ['Add floor', 'Add room', 'Add sharing', 'Review rates'];
    const sharingCounts = Array.from({ length: ownerMode ? 20 : 4 }, (_, index) => index + 1);
    const stepNavigation = `<ol class="layout-wizard-steps" aria-label="Hostel setup progress">${steps.map((label, index) => `<li class="layout-wizard-step ${platformSetupDraft.step === index + 1 ? 'active' : platformSetupDraft.step > index + 1 ? 'complete' : ''}" ${platformSetupDraft.step === index + 1 ? 'aria-current="step"' : ''}><span>${index + 1}</span>${label}</li>`).join('')}</ol>`;
    const floorOptions = [
      ['basement', 'Basement'],
      ['ground', 'Ground floor'],
      ['penthouse', 'Pent house'],
    ];
    let stepContent = '';

    if (platformSetupDraft.step === 1) {
      stepContent = `<form class="layout-wizard-form" ${ownerMode ? 'data-owner-setup-form' : 'data-platform-setup-form'}><fieldset class="layout-choice-group"><legend>Select the type of floors in your building</legend><div class="floor-type-grid">${floorOptions.map(([value, label]) => `<label class="floor-choice"><input type="checkbox" name="floor_types" value="${value}" ${value === 'ground' ? 'checked' : ''}><span>${label}</span></label>`).join('')}</div></fieldset><div class="layout-step-fields"><div class="field"><label for="layout-floor-count">Floors above Ground floor</label><div class="floor-count-stepper"><button type="button" data-floor-count-change="-1" aria-label="Decrease upper floor count">-</button><input id="layout-floor-count" name="upper_floor_count" type="number" min="0" max="99" value="0" required><button type="button" data-floor-count-change="1" aria-label="Increase upper floor count">+</button></div></div><fieldset class="layout-choice-group"><legend>Select the available AC type</legend><div class="ac-choice-grid"><label class="ac-choice"><input type="radio" name="ac_type" value="ac"><span>AC</span></label><label class="ac-choice"><input type="radio" name="ac_type" value="mixed" checked><span>AC + Non AC</span></label></div></fieldset></div><div class="layout-wizard-actions"><button class="secondary-button" type="button" data-layout-wizard-back>Back</button><button class="primary-button" type="submit">Next</button></div></form>`;
    } else if (platformSetupDraft.step === 2) {
      const queuedRooms = platformSetupDraft.rooms.length
        ? `<ul class="room-draft-list">${platformSetupDraft.rooms.map((room, index) => {
          const floor = hostel.floors.find(item => item.id === room.floorId);
          return `<li><span>Room ${escapeHTML(room.roomNumber)} · ${escapeHTML(floor ? platformFloorLabel(floor, hostel.floors) : '')} · ${room.acType === 'ac' ? 'AC' : 'Non-AC'}</span><button type="button" data-remove-room-draft="${index}" aria-label="Remove room ${escapeHTML(room.roomNumber)}">Remove</button></li>`;
        }).join('')}</ul>`
        : '<div class="floor-empty">No rooms added yet.</div>';
      stepContent = `<form class="layout-wizard-form" ${ownerMode ? 'data-owner-room-draft-form' : 'data-platform-room-draft-form'}><div class="layout-step-fields"><div class="field"><label for="layout-room-floor">Floor</label><select id="layout-room-floor" name="floor_id" required>${hostel.floors.map(floor => `<option value="${escapeHTML(floor.id)}">${escapeHTML(platformFloorLabel(floor, hostel.floors))}</option>`).join('')}</select></div><div class="field"><label for="layout-room-number">Room number</label><input id="layout-room-number" name="room_number" required maxlength="20" placeholder="e.g. 105"></div>${roomTypeControl(hostel, 'layout-room-ac-type')}</div><button class="secondary-button" type="submit">Add room</button></form><div class="room-draft-wrap"><div class="section-subtitle">Rooms to configure (${platformSetupDraft.rooms.length})</div>${queuedRooms}</div><div class="layout-wizard-actions"><button class="secondary-button" type="button" data-layout-wizard-back>Back</button><button class="primary-button" type="button" data-layout-wizard-next ${platformSetupDraft.rooms.length ? '' : 'disabled'}>Next</button></div>`;
    } else if (platformSetupDraft.step === 3) {
      const sharingFields = platformSetupDraft.rooms.map((room, index) => {
        const floor = hostel.floors.find(item => item.id === room.floorId);
        return `<div class="field"><label for="layout-share-${index}">Room ${escapeHTML(room.roomNumber)} · ${escapeHTML(floor ? platformFloorLabel(floor, hostel.floors) : '')}</label><select class="platform-layout-select" id="layout-share-${index}" name="share_${index}" required><option value="" disabled ${room.shareCount ? '' : 'selected'}>Sharing Types</option>${sharingCounts.map(count => `<option value="${count}" ${room.shareCount === count ? 'selected' : ''}>${count} sharing</option>`).join('')}</select></div>`;
      }).join('');
      stepContent = `<form class="layout-wizard-form" ${ownerMode ? 'data-owner-sharing-form' : 'data-platform-sharing-form'}><div class="room-draft-list">${sharingFields}</div><div class="layout-wizard-actions"><button class="secondary-button" type="button" data-layout-wizard-back>Back</button><button class="primary-button" type="submit">Next</button></div></form>`;
    } else {
      const rentFields = platformSetupDraft.rooms.map(room => {
        const floor = hostel.floors.find(item => item.id === room.floorId);
        const charge = state.roomTypeCharges.find(item => item.hostel_id === hostel.id && item.floor_type === (floor?.floor_type || 'standard') && item.share_count === room.shareCount && (item.ac_type || 'non_ac') === room.acType);
        const rate = charge ? formatCurrency(charge.monthly_rent_paise) : 'Not configured';
        return `<div class="room-rate-review"><strong>Room ${escapeHTML(room.roomNumber)}</strong><span>${room.shareCount}-sharing · ${room.acType === 'ac' ? 'AC' : 'Non-AC'} · ${escapeHTML(floor ? platformFloorLabel(floor, hostel.floors) : '')}</span><b>${rate}${charge ? '/month' : ''}</b></div>`;
      }).join('');
      stepContent = `<form class="layout-wizard-form" ${ownerMode ? 'data-owner-rent-form' : 'data-platform-rent-form'}><p class="section-subtitle">Rent comes from Room type charges. Rooms without a saved rate will be added at ₹0 until you configure one.</p><div class="room-rate-review-list">${rentFields}</div><div class="layout-wizard-actions"><button class="secondary-button" type="button" data-layout-wizard-back>Back</button><button class="primary-button" type="submit">Create rooms</button></div></form>`;
    }

    const target = ownerMode ? '#hostel-structure' : '#platform-hostel-structure';
    $(target).innerHTML = `<article class="hostel-card"><header class="hostel-card-head"><div><h2 class="hostel-card-title">Hostel setup</h2><div class="hostel-card-meta">${escapeHTML(hostel.name)}</div>${hostelDetailsMarkup(hostel)}</div></header><div class="layout-wizard">${stepNavigation}<section class="layout-wizard-panel"><h3>${steps[platformSetupDraft.step - 1]}</h3>${stepContent}</section></div></article>`;
  }

  function renderPublicHostelListings() {
    const container = $('#public-hostel-listings');
    if (!container) return;
    container.innerHTML = (state.hostels || []).length
      ? state.hostels.map(hostel => `<form class="guest-listing-form" data-public-listing-form data-hostel-id="${escapeHTML(hostel.id)}"><div class="guest-listing-head"><div><h3>${escapeHTML(hostel.name)}</h3><p class="field-help">Guests see the area, availability, listed prices, and this contact number. Your exact address and resident details stay private.</p></div><label class="guest-listing-toggle"><input name="public_listing" type="checkbox" ${hostel.public_listing ? 'checked' : ''}> Publish in guest search</label></div><div class="guest-listing-fields"><label>Area, city, or pincode<input name="location" maxlength="160" value="${escapeHTML(hostel.location || '')}" placeholder="e.g. Madhapur, Hyderabad"></label><label>Guest contact phone<input name="contact_phone" type="tel" inputmode="tel" maxlength="20" value="${escapeHTML(hostel.owner_mobile || '')}" placeholder="10-digit number"></label><label>Latitude<input name="latitude" type="number" step="any" min="-90" max="90" value="${hostel.latitude ?? ''}" placeholder="e.g. 17.4483"></label><label>Longitude<input name="longitude" type="number" step="any" min="-180" max="180" value="${hostel.longitude ?? ''}" placeholder="e.g. 78.3915"></label></div><div class="guest-listing-actions"><button class="secondary-button" type="button" data-listing-use-location>Use this device location</button><button class="primary-button" type="submit">Save guest listing</button><span class="field-help" data-listing-status role="status"></span></div></form>`).join('')
      : '<div class="table-empty">Add a hostel to configure its guest listing.</div>';
  }

  function renderHostelPhotoManagement() {
    const container = $('#hostel-photo-management');
    const hostels = state.hostels || [];
    if (!hostels.length) {
      container.innerHTML = '<div class="table-empty">Add a hostel before uploading photos.</div>';
      return;
    }
    container.innerHTML = hostels.map(hostel => {
      const data = hostelPhotosById.get(hostel.id) || { photos: [], count: 0, total_bytes: 0 };
      const photos = data.photos.map(photo => `
        <figure class="hostel-photo-item">
          <img src="${escapeHTML(photo.url)}" alt="${escapeHTML(hostel.name)} hostel photo" loading="lazy">
          <figcaption><span>${formatFileSize(photo.size_bytes)}</span><button class="hostel-photo-delete" type="button" data-delete-hostel-photo="${escapeHTML(hostel.id)}" data-photo-id="${escapeHTML(photo.id)}">Remove</button></figcaption>
        </figure>`).join('');
      const atLimit = data.count >= HOSTEL_PHOTO_LIMIT || data.total_bytes >= HOSTEL_PHOTO_TOTAL_LIMIT;
      return `<section class="section hostel-photo-manager" data-hostel-photo-manager data-hostel-id="${escapeHTML(hostel.id)}">
        <div class="section-head"><div><h2 class="section-title">${escapeHTML(hostel.name)}</h2><div class="section-subtitle">${data.count} / ${HOSTEL_PHOTO_LIMIT} photos · ${formatFileSize(data.total_bytes)} / 100 MB</div></div></div>
        <div class="hostel-photo-upload">
          <label>Choose photos<input type="file" accept="image/jpeg,image/png,image/webp" multiple data-hostel-photo-input ${atLimit ? 'disabled' : ''}><span class="field-help">JPEG, PNG, or WebP. Maximum 10 MB per photo; images are optimized locally only when quality checks pass.</span></label>
          <button class="primary-button" type="button" data-hostel-photo-upload="${escapeHTML(hostel.id)}" disabled>Upload selected photos</button>
          <span class="hostel-photo-upload-status" data-hostel-photo-status role="alert"></span>
        </div>
        <div class="hostel-photo-grid">${photos || '<div class="table-empty">No photos added yet.</div>'}</div>
      </section>`;
    }).join('');
  }

  async function loadHostelPhotoManagement(statusMessage = null) {
    const hostels = state.hostels || [];
    const galleries = await Promise.all(hostels.map(hostel =>
      apiRequest(`/api/hostels/${encodeURIComponent(hostel.id)}/photos`)
    ));
    hostelPhotosById = new Map(hostels.map((hostel, index) => [hostel.id, galleries[index]]));
    renderHostelPhotoManagement();
    if (statusMessage) {
      const manager = [...document.querySelectorAll('[data-hostel-photo-manager]')]
        .find(item => item.dataset.hostelId === statusMessage.hostelId);
      if (manager) manager.querySelector('[data-hostel-photo-status]').textContent = statusMessage.text;
    }
  }

  function validateHostelPhotoSelection(input) {
    const manager = input.closest('[data-hostel-photo-manager]');
    const data = hostelPhotosById.get(manager.dataset.hostelId) || { photos: [], count: 0, total_bytes: 0 };
    const files = [...input.files];
    const status = manager.querySelector('[data-hostel-photo-status]');
    const uploadButton = manager.querySelector('[data-hostel-photo-upload]');
    let message = '';
    if (!files.length) {
      message = '';
    } else if (data.count + files.length > HOSTEL_PHOTO_LIMIT) {
      message = `Select no more than ${HOSTEL_PHOTO_LIMIT - data.count} additional photo${HOSTEL_PHOTO_LIMIT - data.count === 1 ? '' : 's'}.`;
    } else {
      const oversized = files.find(file => file.size > HOSTEL_PHOTO_SIZE_LIMIT);
      if (oversized) {
        message = `${oversized.name} exceeds 10 MB. Choose a smaller photo.`;
      }
    }
    status.textContent = message || (files.length ? `${files.length} photo${files.length === 1 ? '' : 's'} selected.` : '');
    uploadButton.disabled = !files.length || Boolean(message);
    return !message && files.length > 0;
  }

  function renderPlatformDashboard() {
    const { summary, clients, hostels } = state.platform;
    const clientFilter = $('#platform-client-filter').value || 'active';
    const activeClientCount = new Set(clients.filter(client => client.status === 'active').map(client => client.owner_id)).size;
    const inactiveClientCount = new Set(clients.filter(client => client.status === 'inactive').map(client => client.owner_id)).size;
    const visibleClients = clients.filter(client => client.status === clientFilter);
    const visibleClientCount = new Set(visibleClients.map(client => client.owner_id)).size;
    $('#platform-clients-count').textContent = String(summary.total_clients);
    $('#platform-subscription-received').textContent = formatCurrency(summary.subscription_received_paise);
    $('#platform-subscription-received-count').textContent = `${summary.subscription_received_count} received`;
    $('#platform-subscription-pending').textContent = formatCurrency(summary.subscription_pending_paise);
    $('#platform-subscription-pending-count').textContent = `${summary.subscription_pending_count} pending`;
    $('#platform-client-count').textContent = `${visibleClientCount} ${clientFilter} client${visibleClientCount === 1 ? '' : 's'} · ${visibleClients.length} hostel${visibleClients.length === 1 ? '' : 's'}`;
    $('#platform-client-filter').innerHTML = `<option value="active">Active clients (${activeClientCount})</option><option value="inactive">Inactive clients (${inactiveClientCount})</option>`;
    $('#platform-client-filter').value = clientFilter;
    document.querySelectorAll('[data-platform-step="dashboard"]').forEach(button => {
      button.disabled = clients.length === 0;
    });
    $('#platform-client-list').innerHTML = visibleClients.length
      ? `<table><thead><tr><th>Client name</th><th>Email address</th><th>Hostel name</th><th>Mobile number</th><th>Location</th><th>Registered on</th><th title="Y.M notation: 0.1 is 1 month; 0.12 is 12 months; 1.1 is 13 months.">Age (Y.M)</th><th>Subscription</th><th>Action</th></tr></thead><tbody>${visibleClients.map(client => `<tr><td class="resident-name" data-label="Client name"><span class="platform-client-value">${escapeHTML(client.client_name || client.owner_username)}</span></td><td data-label="Email address"><span class="platform-client-value">${escapeHTML(client.owner_email || '—')}</span></td><td data-label="Hostel name"><span class="platform-client-value">${escapeHTML(client.hostel_name)}</span></td><td data-label="Mobile number"><span class="platform-client-value">${escapeHTML(client.owner_mobile || '—')}</span></td><td data-label="Location"><span class="platform-client-value">${escapeHTML(client.location || '—')}</span></td><td data-label="Registered on"><span class="platform-client-value">${escapeHTML(formatDate(client.registered_on))}</span></td><td data-label="Age (Y.M)"><span class="platform-client-value">${escapeHTML(client.age)}</span></td><td data-label="Subscription"><span class="platform-client-value ${client.subscription_active ? 'payment-paid' : 'payment-unpaid'}">${client.subscription_status === 'trial' ? 'Free trial' : client.subscription_active ? 'Active' : 'Expired'}</span></td><td data-label="Action"><button class="delete-owner-button" type="button" data-delete-owner="${escapeHTML(client.owner_id)}" data-owner-name="${escapeHTML(client.client_name || client.owner_username)}">Delete account</button></td></tr>`).join('')}</tbody></table>`
      : `<div class="table-empty">${clientFilter === 'active' ? 'No active clients registered yet.' : 'No inactive clients. Clients move here after more than two months without a successful sign-in.'}</div>`;
    const referralCodes = state.platform.marketing_referral_codes || [];
    $('#marketing-referral-list').innerHTML = referralCodes.length
      ? `<table><thead><tr><th>Influencer name</th><th>Referral code</th><th>Total joinings</th><th>Status</th><th>Actions</th></tr></thead><tbody>${referralCodes.map(referral => {
        const joiningDetails = referral.joinings.length
          ? referral.joinings.map(joining => `<article class="referral-joining"><div class="referral-joining-head"><strong>${escapeHTML(joining.owner_name)}</strong><span>Joined ${escapeHTML(formatDate(joining.registered_on))}</span></div><div class="referral-joining-contact">${escapeHTML(joining.owner_email || 'Email not recorded')}</div>${joining.hostels.length ? joining.hostels.map(hostel => `<div class="referral-hostel"><strong>${escapeHTML(hostel.hostel_name)}</strong><span>${escapeHTML(hostel.address || 'Address not recorded')}</span><span>${escapeHTML(hostel.location || 'Location not recorded')} · ${escapeHTML(hostel.owner_mobile || 'Mobile not recorded')}</span></div>`).join('') : '<div class="field-help">No active hostel is linked to this owner.</div>'}</article>`).join('')
          : '<div class="table-empty">No completed owner joinings yet.</div>';
        return `<tr><td data-label="Influencer name"><span class="platform-client-value">${escapeHTML(referral.influencer_name)}</span></td><td data-label="Referral code"><span class="platform-client-value marketing-referral-code">${escapeHTML(referral.code)}</span></td><td data-label="Total joinings"><details class="referral-joining-details"><summary>${referral.signup_count} joining${referral.signup_count === 1 ? '' : 's'}</summary><div class="referral-joining-list">${joiningDetails}</div></details></td><td data-label="Status"><span class="platform-client-value ${referral.active ? 'payment-paid' : 'payment-unpaid'}">${referral.active ? 'Active' : 'Inactive'}</span></td><td data-label="Actions"><div class="marketing-referral-actions"><button type="button" data-copy-referral="${escapeHTML(referral.id)}" data-code="${escapeHTML(referral.code)}">Copy</button>${referral.active ? `<button type="button" data-deactivate-referral="${escapeHTML(referral.id)}">Deactivate</button>` : ''}</div></td></tr>`;
      }).join('')}</tbody></table>`
      : '<div class="table-empty">No influencer codes created yet.</div>';
    $('#subscription-count').textContent = `${state.platform.subscriptions.length} subscription payment${state.platform.subscriptions.length === 1 ? '' : 's'}`;
    $('#platform-subscription-list').innerHTML = state.platform.subscriptions.length
      ? `<table><thead><tr><th>Client</th><th>Period</th><th>Amount</th><th>Due</th><th>Status</th><th></th></tr></thead><tbody>${state.platform.subscriptions.map(subscription => `<tr><td class="resident-name" data-label="Client"><span class="platform-client-value">${escapeHTML(subscription.client_name || subscription.owner_username)}</span></td><td data-label="Period"><span class="platform-client-value">${escapeHTML(subscription.billing_period)}</span></td><td data-label="Amount"><span class="platform-client-value">${escapeHTML(formatCurrency(subscription.amount_paise))}</span></td><td data-label="Due"><span class="platform-client-value">${escapeHTML(formatDate(subscription.due_date))}</span></td><td data-label="Status"><span class="platform-client-value"><span class="${subscription.status === 'received' ? 'payment-paid' : 'payment-unpaid'}">${subscription.status === 'received' ? 'Received' : 'Pending'}</span></span></td><td data-label="Action">${subscription.status === 'pending' ? `<button class="mark-paid-button" type="button" data-subscription-received="${escapeHTML(subscription.id)}">Mark received</button>` : ''}</td></tr>`).join('')}</tbody></table>`
      : '<div class="table-empty">No subscription payments recorded yet.</div>';
    const ownerSelect = $('#subscription-owner');
    const previousOwner = ownerSelect.value;
    ownerSelect.innerHTML = state.platform.owners.length
      ? state.platform.owners.map(owner => `<option value="${escapeHTML(owner.owner_id)}">${escapeHTML(owner.client_name || owner.owner_username)} (${escapeHTML(owner.owner_username)})</option>`).join('')
      : '<option value="">No active clients</option>';
    if (state.platform.owners.some(owner => owner.owner_id === previousOwner)) ownerSelect.value = previousOwner;
    $('#platform-subscription-form').querySelector('button[type="submit"]').disabled = !state.platform.owners.length;
    if (selectedPlatformHostelId && !hostels.some(hostel => hostel.id === selectedPlatformHostelId)) selectedPlatformHostelId = '';
  }

  async function refreshPlatformDashboard() {
    const payload = await apiRequest('/api/platform/dashboard');
    state.platform = payload;
    state.roomTypeCharges = payload.room_type_charges || [];
    showPlatformDashboard(payload.user);
    renderPlatformDashboard();
  }

  async function refreshDashboard() {
    const residentSearch = $('#resident-search-all').value.trim() || $('#resident-search').value.trim();
    const params = new URLSearchParams({
      resident_limit: String(state.residentPagination.limit),
      resident_offset: String(state.residentPagination.offset),
      resident_search: residentSearch,
      activity_type: state.activityType,
      activity_limit: String(state.activityPagination.limit),
      activity_offset: String(state.activityPagination.offset),
    });
    const dashboard = await apiRequest(`/api/dashboard?${params}`);
    state.summary = dashboard.summary;
    state.hostels = dashboard.hostels;
    renderPublicHostelListings();
    state.roomTypeCharges = dashboard.room_type_charges || [];
    state.rooms = dashboard.rooms;
    state.residents = dashboard.residents;
    state.payments = dashboard.payments || [];
    state.residentPagination = dashboard.resident_pagination;
    state.activity = dashboard.activity;
    state.activityPagination = dashboard.activity_pagination;
    state.bookings = dashboard.bookings;
    showDashboard(dashboard.user);
    if (!dashboard.summary.subscription?.active) {
      renderOverviewInsights();
      renderPaymentHistory();
      return;
    }
    const bookings = await apiRequest('/api/bookings');
    const [registrations, whatsappBroadcastStatus, monthlyReportSettings] = dashboard.user.role === 'admin'
      ? await Promise.all([
        apiRequest('/api/registration-workspace'),
        apiRequest('/api/whatsapp/broadcast-status'),
        apiRequest('/api/monthly-reports/settings'),
      ])
      : [null, null, null];
    const priorBookingIds = new Set((state.bookings || []).map(booking => booking.id));
    state.newBookingIds = new Set(bookings.filter(booking => !priorBookingIds.has(booking.id)).map(booking => booking.id));
    state.bookings = bookings;
    state.registrations = registrations;
    state.whatsappBroadcastStatus = whatsappBroadcastStatus;
    state.monthlyReportSettings = monthlyReportSettings;
    showDashboard(dashboard.user);
    renderRooms();
    renderResidents();
    renderPaymentHistory();
    renderRosterImport();
    renderWhatsAppBroadcast();
    renderActivity();
    renderBookings();
    renderRegistrationWorkspace();
    renderQrHostels();
    renderHostelTerms();
    const termsHostelSelect = $('#hostel-terms-hostel');
    if (dashboard.user.role === 'admin'
      && termsHostelSelect.value
      && loadedHostelTermsId !== termsHostelSelect.value) {
      await loadHostelTerms(termsHostelSelect.value);
    }
    renderMonthlyReportSettings();
    renderOverviewInsights();
  }

  function renderOwnerResidentServices(data) {
    state.residentServices = data;
    const hostelOptions = data.hostels.length
      ? data.hostels.map(hostel => `<option value="${escapeHTML(hostel.id)}">${escapeHTML(hostel.name)}</option>`).join('')
      : '<option value="">No active hostels</option>';
    ['#resident-menu-hostel', '#resident-announcement-hostel'].forEach(selector => {
      const select = $(selector);
      const previous = select.value;
      select.innerHTML = hostelOptions;
      if (data.hostels.some(hostel => hostel.id === previous)) select.value = previous;
      select.disabled = !data.hostels.length;
    });

    $('#resident-service-posts').innerHTML = data.posts.length
      ? data.posts.map(post => `<article class="resident-service-card"><div><span class="resident-service-kind">${escapeHTML(post.kind)}${post.service_date ? ` · ${escapeHTML(post.service_date)}` : ''}</span><h3>${escapeHTML(post.title)} · ${escapeHTML(post.hostel_name)}</h3><p>${escapeHTML(post.body)}</p></div><button class="delete-room-button" type="button" data-delete-service-post="${escapeHTML(post.id)}">Delete</button></article>`).join('')
      : '<div class="table-empty">No menus or announcements have been posted.</div>';

    $('#resident-complaint-queue').innerHTML = data.complaints.length
      ? data.complaints.map(complaint => `<article class="resident-service-card resident-service-card-wide"><div class="resident-service-details"><span class="resident-service-kind">${escapeHTML(complaint.hostel_name)} · Room ${escapeHTML(complaint.room)} / Bed ${escapeHTML(complaint.bed)} · ${escapeHTML(complaint.created_at)}</span><h3>${escapeHTML(complaint.subject)} — ${escapeHTML(complaint.resident_name)}</h3><p>${escapeHTML(complaint.description)}</p>${complaint.photo_url ? `<a href="${escapeHTML(complaint.photo_url)}" target="_blank" rel="noopener noreferrer">View photo</a>` : ''}</div><form class="resident-service-response" data-owner-complaint-form data-complaint-id="${escapeHTML(complaint.id)}"><label>Status<select name="status"><option value="open" ${complaint.status === 'open' ? 'selected' : ''}>Open</option><option value="in_progress" ${complaint.status === 'in_progress' ? 'selected' : ''}>In progress</option><option value="resolved" ${complaint.status === 'resolved' ? 'selected' : ''}>Resolved</option></select></label><label>Note for resident<textarea name="owner_note" maxlength="1000" rows="2">${escapeHTML(complaint.owner_note)}</textarea></label><button class="secondary-button" type="submit">Save update</button></form></article>`).join('')
      : '<div class="table-empty">No resident complaints.</div>';

    $('#resident-vacate-queue').innerHTML = data.vacate_requests.length
      ? data.vacate_requests.map(request => `<article class="resident-service-card resident-service-card-wide"><div class="resident-service-details"><span class="resident-service-kind">${escapeHTML(request.hostel_name)} · Room ${escapeHTML(request.room)} / Bed ${escapeHTML(request.bed)} · ${escapeHTML(request.created_at)}</span><h3>${escapeHTML(request.resident_name)} · Planned vacate ${escapeHTML(request.planned_checkout_date)}</h3><p>${escapeHTML(request.reason || 'No note provided.')}</p><strong class="resident-request-status">${escapeHTML(request.status)}</strong>${request.owner_response ? `<p>Previous response: ${escapeHTML(request.owner_response)}</p>` : ''}</div>${request.status === 'pending' ? `<form class="resident-service-response" data-owner-vacate-form data-vacate-id="${escapeHTML(request.id)}"><label>Note for resident<textarea name="owner_response" maxlength="1000" rows="2"></textarea></label><div class="resident-service-actions"><button class="primary-button" type="button" data-vacate-action="approved" data-vacate-id="${escapeHTML(request.id)}">Approve</button><button class="secondary-button" type="button" data-vacate-action="rejected" data-vacate-id="${escapeHTML(request.id)}">Decline</button></div></form>` : ''}</article>`).join('')
      : '<div class="table-empty">No vacate requests.</div>';
  }

  async function refreshResidentServices() {
    const data = await apiRequest('/api/owner/resident-services');
    renderOwnerResidentServices(data);
  }

  function activeResidentSearchValue() {
    return ($('#resident-search-all')?.value || $('#resident-search')?.value || '').trim();
  }

  function handleActiveResidentSearch(event) {
    const searchValue = event.currentTarget.value;
    $('#resident-search').value = searchValue;
    $('#resident-search-all').value = searchValue;
    clearTimeout(residentSearchTimer);
    residentSearchTimer = setTimeout(() => loadResidentPage(0, searchValue), 250);
  }

  async function loadResidentPage(offset, searchValue = activeResidentSearchValue()) {
    const requestId = ++residentPageRequestId;
    const params = new URLSearchParams({
      limit: String(state.residentPagination.limit),
      offset: String(offset),
      search: searchValue,
    });
    try {
      const page = await apiRequest(`/api/residents?${params}`);
      if (requestId !== residentPageRequestId) return;
      state.residents = page.residents;
      state.residentPagination = page.pagination;
      renderResidents();
      renderRosterImport();
    } catch (error) {
      if (requestId !== residentPageRequestId) return;
      showToast(error.message);
    }
  }

  function renderLayoutDraft() {
    if (platformSetupDraft.ownerMode) renderHostelStructure();
    else renderPlatformLayout(platformSetupDraft.hostelId);
  }

  async function refreshLayoutDashboard() {
    if (platformSetupDraft.ownerMode) await refreshDashboard();
    else await refreshPlatformDashboard();
  }

  function updatePaymentDate() {
    if (!joiningDate.value) {
      paymentDate.value = '';
      return;
    }
    const [year, month, day] = joiningDate.value.split('-').map(Number);
    const nextMonth = month % 12;
    const nextYear = year + (month === 12 ? 1 : 0);
    const lastDay = new Date(nextYear, nextMonth + 1, 0).getDate();
    paymentDate.value = `${nextYear}-${String(nextMonth + 1).padStart(2, '0')}-${String(Math.min(day, lastDay)).padStart(2, '0')}`;
  }

  function openJoinModal() {
    if (!availableRooms().length) {
      showToast(state.rooms.length ? 'All beds are occupied. Check out a resident to free a bed.' : 'Add a hostel, floor, and room before registering a joiner.');
      return;
    }
    $('#form-error').hidden = true;
    $('#resident-registration-shortcut').hidden = state.user?.role !== 'admin';
    const now = new Date();
    joiningDate.value = new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
    updateMonthlyRentFromRoom(state.rooms.find(room => room.id === roomSelect.value));
    updatePaymentDate();
    joinModal.hidden = false;
    $('#resident-name-input').focus();
  }

  function closeJoinModal() {
    joinModal.hidden = true;
    joinForm.reset();
    joinForm.querySelectorAll('input[type="file"]').forEach(input => updateUploadSizeWarning(input));
    optionalResidentDetails.open = false;
    updateJoinConditionalFields();
    $('#amount-due-field').hidden = true;
    $('#amount-due').required = false;
    $('#amount-due').dataset.rateDefault = 'true';
    monthlyRentInput.dataset.roomRateDefault = 'true';
    floorSelect.value = '';
    roomOptionsForFloor(availableRooms(), '');
  }

  emergencyContactInput.addEventListener('input', updateJoinConditionalFields);
  purposeInput.addEventListener('change', updateJoinConditionalFields);

  function openRoomChargesModal() {
    renderRoomTypeCharges();
    roomChargesModal.hidden = false;
    roomChargesModal.querySelector('input')?.focus();
  }

  function closeRoomChargesModal() {
    roomChargesModal.hidden = true;
  }

  function openWhatsAppReminder(resident) {
    const digits = resident.mobile.replace(/\D/g, '');
    const phone = digits.length === 10 ? `91${digits}` : digits.startsWith('0') ? `91${digits.slice(1)}` : digits;
    const amount = formatCurrency(resident.amount_due_paise);
    const dueDate = formatDate(resident.payment_due_date);
    const message = `Hello ${resident.name}, our records show an outstanding hostel payment of ${amount}, due on ${dueDate}. Please complete payment at your earliest convenience. If you have already paid, please disregard this reminder. Thank you, ${resident.hostel_name}.`;
    window.open(`https://wa.me/${phone}?text=${encodeURIComponent(message)}`, '_blank', 'noopener,noreferrer');
  }

  joinForm.addEventListener('submit', async event => {
    event.preventDefault();
    const photoInputs = [...joinForm.querySelectorAll('input[type="file"]')];
    for (const input of photoInputs) {
      if (!updateUploadSizeWarning(input)) {
        input.reportValidity();
        return;
      }
    }
    const submit = joinForm.querySelector('button[type="submit"]');
    const photoStatus = $('#join-photo-status');
    submit.disabled = true;
    $('#form-error').hidden = true;
    const payload = new FormData(joinForm);
    payload.delete('payment_due_date');
    ['person_photo', 'aadhaar_photo'].forEach(name => {
      if (!joinForm.elements.namedItem(name).files.length) payload.delete(name);
    });
    try {
      for (const name of ['person_photo', 'aadhaar_photo']) {
        const file = joinForm.elements.namedItem(name).files[0];
        if (!file || file.type === 'application/pdf') continue;
        const prepared = await window.prepareImageForUpload(
          file,
          message => { photoStatus.textContent = message; },
        );
        payload.set(name, prepared, prepared.name);
      }
      await apiRequest('/api/residents', { method: 'POST', body: payload });
      closeJoinModal();
      await refreshDashboard();
      showToast('Resident checked in and bed assigned.');
    } catch (error) {
      $('#form-error').textContent = error.message;
      $('#form-error').hidden = false;
    } finally {
      photoStatus.textContent = '';
      submit.disabled = false;
    }
  });

  document.addEventListener('submit', async event => {
    const form = event.target;
    if (form.matches('[data-public-listing-form]')) {
      event.preventDefault();
      const submit = form.querySelector('button[type="submit"]');
      const status = form.querySelector('[data-listing-status]');
      const values = new FormData(form);
      submit.disabled = true;
      status.textContent = 'Saving listing…';
      try {
        await apiRequest(`/api/hostels/${encodeURIComponent(form.dataset.hostelId)}/public-listing`, {
          method: 'PUT',
          body: JSON.stringify({
            public_listing: values.get('public_listing') === 'on',
            location: values.get('location'),
            contact_phone: values.get('contact_phone'),
            latitude: values.get('latitude') ? Number(values.get('latitude')) : null,
            longitude: values.get('longitude') ? Number(values.get('longitude')) : null,
          }),
        });
        await refreshDashboard();
        showToast('Guest listing saved.');
      } catch (error) {
        status.textContent = error.message;
      } finally {
        if (submit.isConnected) submit.disabled = false;
      }
      return;
    }

    if (form.matches('[data-room-number-edit-form]')) {
      event.preventDefault();
      const submit = form.querySelector('button[type="submit"]');
      submit.disabled = true;
      try {
        const payload = new FormData(form);
        const updated = await apiRequest(`/api/rooms/${encodeURIComponent(form.dataset.roomId)}/number`, {
          method: 'PATCH',
          body: JSON.stringify({ room_number: String(payload.get('room_number')).trim() }),
        });
        await refreshDashboard();
        showToast(`Room number updated from ${updated.previous_room_number} to ${updated.room_number}.`);
      } catch (error) {
        showToast(error.message);
      } finally {
        if (submit.isConnected) submit.disabled = false;
      }
      return;
    }

    if (form.matches('[data-room-bed-count-form]')) {
      event.preventDefault();
      const submit = form.querySelector('button[type="submit"]');
      submit.disabled = true;
      try {
        const payload = new FormData(form);
        const updated = await apiRequest(`/api/rooms/${encodeURIComponent(form.dataset.roomId)}/beds`, {
          method: 'PATCH',
          body: JSON.stringify({ share_count: Number(payload.get('share_count')) }),
        });
        await refreshDashboard();
        showToast(`Room capacity updated from ${updated.previous_share_count} to ${updated.share_count} beds.`);
      } catch (error) {
        showToast(error.message);
      } finally {
        if (submit.isConnected) submit.disabled = false;
      }
      return;
    }

    if (form.matches('[data-resident-document-upload]')) {
      event.preventDefault();
      const documentInput = form.querySelector('input[type="file"]');
      if (!updateUploadSizeWarning(documentInput)) {
        documentInput.reportValidity();
        return;
      }
      const submit = form.querySelector('button[type="submit"]');
      const status = form.querySelector('[data-upload-status]');
      const residentId = form.dataset.residentId;
      submit.disabled = true;
      status.textContent = 'Uploading encrypted document…';
      try {
        const file = documentInput.files[0];
        const prepared = await window.prepareImageForUpload(
          file,
          message => { status.textContent = message; },
        );
        const payload = new FormData(form);
        payload.set('document', prepared, prepared.name);
        await apiRequest(`/api/residents/${encodeURIComponent(residentId)}/documents`, {
          method: 'POST',
          body: payload,
        });
      } catch (error) {
        status.textContent = error.message;
        return;
      } finally {
        submit.disabled = false;
      }
      try {
        await refreshDashboard();
        const resident = await apiRequest(`/api/residents/${encodeURIComponent(residentId)}`);
        renderResidentDetails(resident);
        showToast('Resident document uploaded securely.');
      } catch (error) {
        showToast(`Photo uploaded, but the resident details did not refresh: ${error.message}`);
      }
      return;
    }

    if (form.matches('[data-resident-profile]')) {
      event.preventDefault();
      const submit = form.querySelector('button[type="submit"]');
      const status = form.querySelector('[data-profile-status]');
      const residentId = form.dataset.residentId;
      const payload = Object.fromEntries(new FormData(form).entries());
      const aadhaarInput = form.elements.namedItem('aadhaar');
      if (aadhaarInput?.dataset.preserveEmpty === 'true' && !aadhaarInput.value.trim()) {
        delete payload.aadhaar;
      }
      submit.disabled = true;
      status.textContent = 'Saving details…';
      try {
        await apiRequest(`/api/residents/${encodeURIComponent(residentId)}/profile`, {
          method: 'PATCH',
          body: JSON.stringify(payload),
        });
      } catch (error) {
        status.textContent = error.message;
        submit.disabled = false;
        return;
      }
      submit.disabled = false;
      try {
        await refreshDashboard();
        const resident = await apiRequest(`/api/residents/${encodeURIComponent(residentId)}`);
        renderResidentDetails(resident);
        showToast('Resident details saved securely.');
      } catch (error) {
        status.textContent = `Details saved, but the profile did not refresh: ${error.message}`;
        showToast(`Details saved, but the profile did not refresh: ${error.message}`);
      }
      return;
    }

    if (form.id === 'whatsapp-broadcast-form') {
      event.preventDefault();
      const hostelId = $('#whatsapp-broadcast-hostel').value;
      const hostel = state.hostels.find(item => item.id === hostelId);
      const eligibleCount = state.summary.whatsapp_opt_in_by_hostel[hostelId] || 0;
      if (!hostel || !eligibleCount) {
        renderWhatsAppBroadcast();
        return;
      }
      if (!window.confirm(`Send this WhatsApp announcement individually to ${eligibleCount} opted-in active guest${eligibleCount === 1 ? '' : 's'} at ${hostel.name}? Check the approved template before sending; do not retry if some deliveries fail.`)) return;

      const submit = $('#send-whatsapp-broadcast');
      submit.disabled = true;
      let outcome = '';
      try {
        const result = await apiRequest('/api/whatsapp/broadcast', {
          method: 'POST',
          body: JSON.stringify({
            hostel_id: hostelId,
            message: $('#whatsapp-broadcast-message').value.trim(),
          }),
        });
        try {
          await refreshDashboard();
        } catch (error) {
          showToast(`Broadcast request completed, but the dashboard did not refresh: ${error.message}`);
        }
        const failures = result.failed_residents || [];
        outcome = failures.length
          ? `Sent ${result.sent_count} of ${result.recipient_count}; failed for ${failures.map(resident => resident.name).join(', ')}. Check delivery status before retrying.`
          : `Sent to ${result.sent_count} opted-in guest${result.sent_count === 1 ? '' : 's'}.`;
        $('#whatsapp-broadcast-status').textContent = outcome;
        const failureReason = failures.find(resident => resident.reason)?.reason;
        showToast(failures.length
          ? `Broadcast completed with ${failures.length} delivery failure${failures.length === 1 ? '' : 's'}${failureReason ? ` · ${failureReason}` : ''}.`
          : 'WhatsApp announcement sent.');
      } catch (error) {
        showToast(error.message);
      } finally {
        renderWhatsAppBroadcast();
        if (outcome) $('#whatsapp-broadcast-status').textContent = outcome;
      }
      return;
    }

    if (form.matches('[data-registration-approval]')) {
      event.preventDefault();
      const submit = form.querySelector('button[type="submit"]');
      const payload = new FormData(form);
      submit.disabled = true;
      try {
        await apiRequest(`/api/registration-applications/${encodeURIComponent(form.dataset.registrationApproval)}/approve`, {
          method: 'POST',
          body: JSON.stringify({
            room_id: payload.get('room_id'),
            bed_number: Number(payload.get('bed_number')),
            joining_date: payload.get('joining_date'),
            payment_status: payload.get('payment_status'),
            amount_due: payload.get('payment_status') === 'unpaid' ? Number(payload.get('amount_due')) : 0,
            monthly_rent: payload.get('monthly_rent') || null,
            advance_amount: Number(payload.get('advance_amount') || 0),
            refundable_amount: Number(payload.get('refundable_amount') || 0),
          }),
        });
        await refreshDashboard();
        showToast('Application approved and resident checked in.');
      } catch (error) {
        showToast(error.message);
      } finally {
        submit.disabled = false;
      }
      return;
    }

    if (form.matches('[data-platform-setup-form], [data-owner-setup-form]')) {
      event.preventDefault();
      const ownerMode = form.matches('[data-owner-setup-form]');
      const submit = form.querySelector('button[type="submit"]');
      const payload = new FormData(form);
      const floorTypes = payload.getAll('floor_types');
      const upperFloorCount = Number(payload.get('upper_floor_count'));
      if (!floorTypes.length && upperFloorCount === 0) {
        showToast('Add at least one floor or upper level.');
        return;
      }
      submit.disabled = true;
      try {
        const setupPath = ownerMode
          ? `/api/hostels/${encodeURIComponent(platformSetupDraft.hostelId)}/setup`
          : `/api/platform/hostels/${encodeURIComponent(platformSetupDraft.hostelId)}/setup`;
        await apiRequest(setupPath, {
          method: 'PUT',
          body: JSON.stringify({
            floor_types: floorTypes,
            upper_floor_count: upperFloorCount,
            ac_type: payload.get('ac_type'),
          }),
        });
        platformSetupDraft.step = 2;
        await refreshLayoutDashboard();
        showToast('Floors added. Add the rooms for this hostel.');
      } catch (error) {
        showToast(error.message);
      } finally {
        submit.disabled = false;
      }
      return;
    }

    if (form.matches('[data-platform-room-draft-form], [data-owner-room-draft-form]')) {
      event.preventDefault();
      const payload = new FormData(form);
      const roomNumber = String(payload.get('room_number')).trim();
      const duplicate = platformSetupDraft.rooms.some(room =>
        room.floorId === payload.get('floor_id') && room.roomNumber.toLocaleLowerCase() === roomNumber.toLocaleLowerCase());
      if (duplicate) {
        showToast('That room number is already in the setup list for this floor.');
        return;
      }
      platformSetupDraft.rooms.push({
        floorId: payload.get('floor_id'),
        roomNumber,
        acType: payload.get('ac_type'),
        shareCount: null,
      });
      renderLayoutDraft();
      $('#layout-room-number').focus();
      return;
    }

    if (form.matches('[data-platform-sharing-form], [data-owner-sharing-form]')) {
      event.preventDefault();
      const payload = new FormData(form);
      platformSetupDraft.rooms.forEach((room, index) => {
        room.shareCount = Number(payload.get(`share_${index}`));
      });
      platformSetupDraft.step = 4;
      renderLayoutDraft();
      return;
    }

    if (form.matches('[data-platform-rent-form], [data-owner-rent-form]')) {
      event.preventDefault();
      const ownerMode = form.matches('[data-owner-rent-form]');
      const submit = form.querySelector('button[type="submit"]');
      submit.disabled = true;
      try {
        for (const room of [...platformSetupDraft.rooms]) {
          const roomPath = ownerMode
            ? `/api/floors/${encodeURIComponent(room.floorId)}/rooms`
            : `/api/platform/floors/${encodeURIComponent(room.floorId)}/rooms`;
          await apiRequest(roomPath, {
            method: 'POST',
            body: JSON.stringify({
              room_number: room.roomNumber,
              share_count: room.shareCount,
              ac_type: room.acType,
            }),
          });
          platformSetupDraft.rooms.shift();
        }
        platformSetupDraft.step = 5;
        if (ownerMode) layoutEditHostelId = '';
        await refreshLayoutDashboard();
        showToast('Rooms saved with rates from Room type charges.');
      } catch (error) {
        await refreshLayoutDashboard();
        showToast(error.message);
      } finally {
        submit.disabled = false;
      }
      return;
    }

    if (form.matches('[data-room-charges-form]')) {
      event.preventDefault();
      const submit = form.querySelector('button[type="submit"]');
      const payload = new FormData(form);
      const charges = [...form.querySelectorAll('input[data-share-count]')]
        .filter(input => String(payload.get(input.name)).trim() !== '')
        .map(input => ({
          floor_type: input.dataset.floorType,
          share_count: Number(input.dataset.shareCount),
          ac_type: input.dataset.acType,
          monthly_rent: Number(payload.get(input.name)),
        }));
      if (!charges.length) {
        showToast('Enter a price for at least one sharing type.');
        return;
      }
      submit.disabled = true;
      try {
        await apiRequest(`/api/hostels/${encodeURIComponent(form.dataset.hostelId)}/room-charges`, {
          method: 'PUT',
          body: JSON.stringify({ charges }),
        });
        await refreshDashboard();
        showToast('Room type charges saved and applied to matching rooms.');
      } catch (error) {
        showToast(error.message);
      } finally {
        submit.disabled = false;
      }
      return;
    }

    if (form.id === 'platform-subscription-form') {
      event.preventDefault();
      const submit = form.querySelector('button[type="submit"]');
      submit.disabled = true;
      try {
        const payload = new FormData(form);
        await apiRequest('/api/platform/subscriptions', {
          method: 'POST',
          body: JSON.stringify({
            owner_id: payload.get('owner_id'),
            billing_period: payload.get('billing_period'),
            amount: Number(payload.get('amount')),
            due_date: payload.get('due_date'),
          }),
        });
        form.reset();
        await refreshPlatformDashboard();
        showToast('Subscription payment recorded as pending.');
      } catch (error) {
        showToast(error.message);
      } finally {
        submit.disabled = !state.platform?.owners.length;
      }
      return;
    }

    if (form.id === 'marketing-referral-form') {
      event.preventDefault();
      const submit = form.querySelector('button[type="submit"]');
      const status = $('#marketing-referral-status');
      submit.disabled = true;
      status.hidden = true;
      try {
        const payload = new FormData(form);
        const created = await apiRequest('/api/platform/referral-codes', {
          method: 'POST',
          body: JSON.stringify({
            influencer_name: payload.get('influencer_name'),
            code: payload.get('code') || null,
          }),
        });
        form.reset();
        await refreshPlatformDashboard();
        status.textContent = `Created ${created.code} for ${created.influencer_name}.`;
        status.hidden = false;
      } catch (error) {
        status.textContent = error.message;
        status.hidden = false;
      } finally {
        submit.disabled = false;
      }
      return;
    }

    if (form.id === 'platform-client-form') {
      event.preventDefault();
      const submit = form.querySelector('button[type="submit"]');
      submit.disabled = true;
      try {
        const payload = new FormData(form);
        const created = await apiRequest('/api/platform/clients', {
          method: 'POST',
          body: JSON.stringify({
            client_name: payload.get('client_name'),
            owner_username: payload.get('owner_username'),
            owner_email: payload.get('owner_email'),
            password: payload.get('password'),
            hostel_name: payload.get('hostel_name'),
            hostel_address: payload.get('hostel_address'),
            location: payload.get('location'),
            owner_mobile: payload.get('owner_mobile'),
          }),
        });
        form.reset();
        platformSetupDraft = { hostelId: created.hostel_id, step: 1, rooms: [] };
        await refreshPlatformDashboard();
        showPlatformStep('dashboard');
        showToast('Hostel owner and first hostel registered. The owner can now configure their layout.');
      } catch (error) {
        showToast(error.message);
      } finally {
        submit.disabled = false;
      }
      return;
    }

    if (form.matches('[data-platform-floor-form]')) {
      event.preventDefault();
      const submit = form.querySelector('button[type="submit"]');
      submit.disabled = true;
      try {
        const payload = new FormData(form);
        await apiRequest(`/api/platform/hostels/${encodeURIComponent(form.dataset.hostelId)}/floors`, {
          method: 'POST',
          body: JSON.stringify({ floor_number: Number(payload.get('floor_number')) }),
        });
        await refreshPlatformDashboard();
        showToast('Floor added to the hostel layout.');
      } catch (error) {
        showToast(error.message);
      } finally {
        submit.disabled = false;
      }
      return;
    }

    if (form.matches('[data-platform-room-form]')) {
      event.preventDefault();
      const submit = form.querySelector('button[type="submit"]');
      submit.disabled = true;
      try {
        const payload = new FormData(form);
        await apiRequest(`/api/platform/floors/${encodeURIComponent(form.dataset.floorId)}/rooms`, {
          method: 'POST',
          body: JSON.stringify({
            room_number: payload.get('room_number'),
            share_count: Number(payload.get('share_count')),
            ac_type: payload.get('ac_type'),
          }),
        });
        await refreshPlatformDashboard();
        showToast('Room added to the hostel layout.');
      } catch (error) {
        showToast(error.message);
      } finally {
        submit.disabled = false;
      }
      return;
    }

    if (form.matches('[data-rent-form]')) {
      event.preventDefault();
      const submit = form.querySelector('button[type="submit"]');
      submit.disabled = true;
      try {
        const payload = new FormData(form);
        await apiRequest(`/api/rooms/${encodeURIComponent(form.dataset.roomId)}/rent`, {
          method: 'PATCH',
          body: JSON.stringify({ monthly_rent: Number(payload.get('monthly_rent')) }),
        });
        await refreshDashboard();
        showToast('Monthly room rent updated.');
      } catch (error) {
        showToast(error.message);
      } finally {
        submit.disabled = false;
      }
      return;
    }

    if (form.id === 'hostel-form') {
      event.preventDefault();
      const submit = form.querySelector('button[type="submit"]');
      submit.disabled = true;
      try {
        const payload = new FormData(form);
        await apiRequest('/api/owner/hostels', {
          method: 'POST',
          body: JSON.stringify({ name: payload.get('name') }),
        });
        form.reset();
        await refreshDashboard();
        showToast('Hostel added. Add floors and rooms to configure beds.');
      } catch (error) {
        showToast(error.message);
      } finally {
        submit.disabled = false;
      }
      return;
    }

    if (form.matches('[data-floor-batch-form]')) {
      event.preventDefault();
      const submit = form.querySelector('button[type="submit"]');
      submit.disabled = true;
      try {
        const payload = new FormData(form);
        const floorCount = Number(payload.get('floor_count'));
        await apiRequest(`/api/hostels/${encodeURIComponent(form.dataset.hostelId)}/floors/batch`, {
          method: 'POST',
          body: JSON.stringify({
            floor_count: floorCount,
            floor_type: payload.get('floor_type'),
          }),
        });
        await refreshDashboard();
        showToast(`${floorCount} floor${floorCount === 1 ? '' : 's'} added. Configure the rooms on each floor.`);
      } catch (error) {
        showToast(error.message);
      } finally {
        submit.disabled = false;
      }
      return;
    }

    if (form.matches('[data-room-layout-form]')) {
      event.preventDefault();
      const activeSubmit = event.submitter || form.querySelector('button[type="submit"]:not([disabled])');
      const copyLayout = form.querySelector('[data-copy-layout-toggle]')?.checked || false;
      if (!activeSubmit) return;
      activeSubmit.disabled = true;
      try {
        const payload = new FormData(form);
        if (copyLayout) {
          const result = await apiRequest(`/api/floors/${encodeURIComponent(form.dataset.floorId)}/rooms/copy-layout`, {
            method: 'POST',
            body: JSON.stringify({ source_floor_id: payload.get('source_floor_id') }),
          });
          selectedStructureFloorIds.set(form.dataset.hostelId, form.dataset.floorId);
          await refreshDashboard();
          showToast(`${result.created_count} rooms copied to ${floorLabel(result.floor_number)}.`);
          return;
        }
        await apiRequest(`/api/floors/${encodeURIComponent(form.dataset.floorId)}/rooms`, {
          method: 'POST',
          body: JSON.stringify({
            room_number: payload.get('room_number'),
            share_count: Number(payload.get('share_count')),
            ac_type: payload.get('ac_type'),
          }),
        });
        form.reset();
        await refreshDashboard();
        showToast('Room added with its sharing capacity.');
      } catch (error) {
        showToast(error.message);
      } finally {
        if (activeSubmit.isConnected) activeSubmit.disabled = false;
      }
    }
  });

  $('#payment-status').addEventListener('change', event => {
    const unpaid = event.target.value === 'unpaid';
    $('#amount-due-field').hidden = !unpaid;
    $('#amount-due').required = false;
    if (unpaid) updateAmountDueFromRoom();
    else {
      $('#amount-due').value = '';
      $('#amount-due').dataset.rateDefault = 'false';
    }
  });
  $('#registration-whatsapp').addEventListener('input', event => event.target.setCustomValidity(''));
  monthlyRentInput.addEventListener('input', () => {
    monthlyRentInput.dataset.roomRateDefault = 'false';
    updateAmountDueFromRoom();
  });
  $('#amount-due').addEventListener('input', () => { $('#amount-due').dataset.rateDefault = 'false'; });
  floorSelect.addEventListener('change', () => {
    roomOptionsForFloor(availableRooms(), floorSelect.value);
  });
  roomSelect.addEventListener('change', renderBedOptions);
  joiningDate.addEventListener('input', updatePaymentDate);
  $('#resident-search').addEventListener('input', handleActiveResidentSearch);
  $('#resident-search-all').addEventListener('input', handleActiveResidentSearch);
  $('#exited-resident-search').addEventListener('input', () => loadExitedResidents(0));
  $('#open-exited-residents').addEventListener('click', async () => {
    const section = $('#exited-residents-section');
    section.hidden = false;
    await loadExitedResidents(0);
    section.scrollIntoView({ behavior: 'smooth', block: 'start' });
  });
  $('#whatsapp-broadcast-hostel').addEventListener('change', renderWhatsAppBroadcast);
  $('#whatsapp-broadcast-message').addEventListener('input', renderWhatsAppBroadcast);
  $('#hostel-terms-hostel').addEventListener('change', async event => {
    if ($('#hostel-terms-text').value.trim() !== savedHostelTerms
      && !window.confirm('Discard unsaved changes to this hostel’s rules?')) {
      event.currentTarget.value = loadedHostelTermsId;
      return;
    }
    await loadHostelTerms(event.currentTarget.value);
  });
  $('#hostel-terms-form').addEventListener('submit', async event => {
    event.preventDefault();
    const hostelId = $('#hostel-terms-hostel').value;
    const textarea = $('#hostel-terms-text');
    const status = $('#hostel-terms-status');
    const submit = $('#save-hostel-terms');
    if (!hostelId) return;
    if (textarea.value.trim() === savedHostelTerms) {
      status.textContent = 'No changes to save.';
      return;
    }
    submit.disabled = true;
    status.textContent = 'Saving rules…';
    try {
      const terms = await apiRequest(`/api/hostels/${encodeURIComponent(hostelId)}/terms`, {
        method: 'PUT',
        body: JSON.stringify({ terms_text: textarea.value }),
      });
      textarea.value = terms.terms_text;
      savedHostelTerms = terms.terms_text;
      loadedHostelTermsId = hostelId;
      status.textContent = `Saved as version ${terms.terms_version}. It will be shown on future registration submissions.`;
      showToast('Hostel terms and conditions saved.');
    } catch (error) {
      status.textContent = error.message;
    } finally {
      submit.disabled = false;
    }
  });
  $('#monthly-report-hostel').addEventListener('change', renderMonthlyReportSettings);
  $('#monthly-report-settings-form').addEventListener('submit', async event => {
    event.preventDefault();
    const submit = $('#save-monthly-report-settings');
    submit.disabled = true;
    try {
      await apiRequest(
        `/api/hostels/${encodeURIComponent($('#monthly-report-hostel').value)}/monthly-report-settings`,
        {
          method: 'PUT',
          body: JSON.stringify({
            email_recipients: $('#monthly-report-emails').value.trim(),
            whatsapp_number: $('#monthly-report-whatsapp').value.trim(),
          }),
        },
      );
      state.monthlyReportSettings = await apiRequest('/api/monthly-reports/settings');
      renderMonthlyReportSettings();
      showToast('Monthly report recipients saved.');
    } catch (error) {
      showToast(error.message);
    } finally {
      submit.disabled = false;
    }
  });
  $('#download-annual-report').addEventListener('click', async event => {
    const button = event.currentTarget;
    const hostelId = $('#monthly-report-hostel').value;
    const year = Number($('#monthly-report-year').value);
    if (!hostelId || !Number.isInteger(year) || year < 2000 || year > 2100) {
      showToast('Choose a hostel and valid report year.');
      return;
    }
    button.disabled = true;
    try {
      const response = await fetch(
        `/api/hostels/${encodeURIComponent(hostelId)}/reports/annual.xlsx?year=${year}`,
        { credentials: 'same-origin', cache: 'no-store' },
      );
      if (!response.ok) {
        const payload = await response.json().catch(() => null);
        throw new Error(payload?.detail || 'Could not download the Excel report.');
      }
      const downloadUrl = URL.createObjectURL(await response.blob());
      const link = document.createElement('a');
      link.href = downloadUrl;
      link.download = `Hostel-Report-${year}.xlsx`;
      document.body.appendChild(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(downloadUrl);
    } catch (error) {
      showToast(error.message);
    } finally {
      button.disabled = false;
    }
  });
  $('#monthly-report-year').value = String(new Date().getFullYear());
  $('#roster-import-image').addEventListener('change', readRosterImage);
  $('#roster-import-hostel').addEventListener('change', () => {
    updateRosterImportStatus();
    updateRosterAssignments();
  });
  $('#roster-add-row-manual').addEventListener('click', () => {
    rosterImportRows.push(newRosterRow());
    renderRosterRows();
  });
  $('#roster-add-row').addEventListener('click', () => {
    rosterImportRows.push(newRosterRow());
    renderRosterRows();
  });
  $('#roster-import-rows').addEventListener('input', event => {
    if (!event.target.matches('[data-roster-field]')) return;
    const rowElement = event.target.closest('[data-roster-row]');
    const row = rosterImportRows[Number(rowElement.dataset.rosterRow)];
    row[event.target.dataset.rosterField] = event.target.type === 'checkbox'
      ? event.target.checked
      : event.target.value;
    updateRosterAssignments();
  });
  $('#roster-import-rows').addEventListener('change', event => {
    if (!event.target.matches('[data-roster-field]')) return;
    const rowElement = event.target.closest('[data-roster-row]');
    const row = rosterImportRows[Number(rowElement.dataset.rosterRow)];
    row[event.target.dataset.rosterField] = event.target.type === 'checkbox'
      ? event.target.checked
      : event.target.value;
    updateRosterAssignments();
  });
  $('#confirm-roster-import').addEventListener('click', async event => {
    const button = event.currentTarget;
    if (button.disabled) return;
    const importHostel = state.hostels.find(hostel => hostel.id === $('#roster-import-hostel').value);
    if (!window.confirm(
      `Import ${rosterImportRows.length} residents into ${importHostel?.name || 'this hostel'}? ` +
      'Confirm that every row and bed preview is correct. Duplicate resident numbers and unavailable beds will be rejected.'
    )) return;
    button.disabled = true;
    $('#roster-import-error').hidden = true;
    try {
      const result = await apiRequest('/api/residents/roster-import', {
        method: 'POST',
        body: JSON.stringify({
          hostel_id: $('#roster-import-hostel').value,
          rows: rosterImportRows.map(row => ({
            name: row.name.trim(),
            room_number: row.room_number.trim(),
            mobile: row.mobile.trim(),
            payment_due_date: row.payment_due_date,
            emergency_contact: row.emergency_contact.trim() || null,
            whatsapp_opt_in: row.whatsapp_opt_in,
          })),
        }),
      });
      const hostel = state.hostels.find(item => item.id === $('#roster-import-hostel').value);
      if (hostel) {
        hostel.roster_imported_at = new Date().toISOString();
        hostel.roster_import_count = Number(hostel.roster_import_count || 0) + 1;
      }
      rosterImportRows = [];
      $('#roster-import-image').value = '';
      $('#roster-import-review').hidden = true;
      $('#roster-import-status').textContent = `Import complete: ${result.imported_count} resident${result.imported_count === 1 ? '' : 's'} saved.`;
      renderRosterImport();
      try {
        await refreshDashboard();
        showToast(`${result.imported_count} existing resident${result.imported_count === 1 ? '' : 's'} imported.`);
      } catch (error) {
        showToast(`Import completed, but the dashboard did not refresh: ${error.message}`);
      }
    } catch (error) {
      $('#roster-import-error').textContent = error.message;
      $('#roster-import-error').hidden = false;
      updateRosterAssignments();
    }
  });
  $('#roster-import-rows').addEventListener('click', event => {
    const removeButton = event.target.closest('[data-roster-remove]');
    if (!removeButton) return;
    rosterImportRows.splice(Number(removeButton.dataset.rosterRemove), 1);
    renderRosterRows();
  });
  document.addEventListener('input', event => {
    if (event.target === platformOwnerPassword) updatePlatformPasswordRules();
    if (event.target.matches('[data-registration-monthly-rent]')) {
      const form = event.target.closest('[data-registration-approval]');
      event.target.dataset.roomRateDefault = 'false';
      updateRegistrationAmountDue(form);
    }
    if (event.target.matches('[data-registration-amount-due]')) {
      event.target.dataset.rateDefault = 'false';
    }
  });
  updatePlatformPasswordRules();
  document.addEventListener('change', event => {
    if (event.target.matches('#person-photo, #aadhaar-photo, [data-resident-document-upload] input[type="file"]')) {
      updateUploadSizeWarning(event.target);
    }
    if (event.target.matches('[data-hostel-photo-input]')) {
      validateHostelPhotoSelection(event.target);
    }
    if (event.target.id === 'platform-client-filter' && state.platform) {
      renderPlatformDashboard();
    }
    if (event.target.matches('[data-copy-layout-toggle]')) {
      updateRoomLayoutMode(event.target.closest('[data-room-layout-form]'));
    }
    if (event.target.matches('[data-copy-layout-source]')) {
      updateRoomCopyPreview(event.target.closest('[data-room-layout-form]'));
    }
    if (event.target.matches('[data-room-charge-share-selection]')) {
      const form = event.target.closest('[data-room-charges-form]');
      const addButton = form?.querySelector('[data-add-room-charge-sharing]');
      if (addButton) addButton.disabled = !event.target.value;
    }
    if (event.target.matches('[data-registration-floor]')) {
      const form = event.target.closest('[data-registration-approval]');
      const rooms = state.rooms.filter(room =>
        room.hostel_id === form.dataset.hostelId
        && room.floor_id === event.target.value
        && room.available_beds > 0
        && !room.reserved
      );
      const roomSelect = form.querySelector('[data-registration-room]');
      const bedSelect = form.querySelector('[data-registration-bed]');
      roomSelect.innerHTML = `<option value="" selected disabled>Choose a room</option>${rooms.map(room => `<option value="${escapeHTML(room.id)}">Room ${escapeHTML(room.room_number)} · ${room.available_beds} available</option>`).join('')}`;
      roomSelect.disabled = !rooms.length;
      bedSelect.innerHTML = '<option value="" selected disabled>Choose a room first</option>';
      bedSelect.disabled = true;
      const monthlyRent = form.querySelector('[data-registration-monthly-rent]');
      if (monthlyRent.dataset.roomRateDefault !== 'false') {
        monthlyRent.value = '';
        updateRegistrationAmountDue(form);
      }
    }
    if (event.target.matches('[data-registration-room]')) {
      const form = event.target.closest('[data-registration-approval]');
      const room = state.rooms.find(item => item.id === event.target.value);
      const bedSelect = form.querySelector('[data-registration-bed]');
      const beds = room ? room.beds.filter(bed => !bed.occupied && !bed.reserved) : [];
      bedSelect.innerHTML = beds.length
        ? `<option value="" selected disabled>Choose a bed</option>${beds.map(bed => `<option value="${bed.number}">Bed ${bed.number}</option>`).join('')}`
        : '<option value="" selected disabled>No beds available</option>';
      bedSelect.disabled = !beds.length;
      const monthlyRent = form.querySelector('[data-registration-monthly-rent]');
      if (monthlyRent.dataset.roomRateDefault !== 'false') {
        monthlyRent.value = roomRateInputValue(room);
        updateRegistrationAmountDue(form);
      }
    }
    if (event.target.matches('[data-registration-payment]')) {
      const form = event.target.closest('[data-registration-approval]');
      const amountField = form.querySelector('[data-registration-amount-field]');
      const amountInput = amountField.querySelector('input');
      const unpaid = event.target.value === 'unpaid';
      amountField.hidden = !unpaid;
      amountInput.required = unpaid;
      if (unpaid) updateRegistrationAmountDue(form);
      else {
        amountInput.value = '';
        amountInput.dataset.rateDefault = 'true';
      }
    }
  });
  document.addEventListener('click', async event => {
    const photoUploadButton = event.target.closest('[data-hostel-photo-upload]');
    if (photoUploadButton) {
      const manager = photoUploadButton.closest('[data-hostel-photo-manager]');
      const input = manager.querySelector('[data-hostel-photo-input]');
      if (!validateHostelPhotoSelection(input)) return;
      const files = [...input.files];
      const hostelId = photoUploadButton.dataset.hostelPhotoUpload;
      const status = manager.querySelector('[data-hostel-photo-status]');
      const currentTotalBytes = (hostelPhotosById.get(hostelId) || { total_bytes: 0 }).total_bytes;
      let uploaded = 0;
      let uploadError = '';
      photoUploadButton.disabled = true;
      input.disabled = true;
      try {
        const preparedFiles = [];
        for (const file of files) {
          const prepared = await window.prepareImageForUpload(
            file,
            message => { status.textContent = message; },
          );
          preparedFiles.push(prepared);
        }
        const preparedBytes = preparedFiles.reduce((total, file) => total + file.size, 0);
        if (currentTotalBytes + preparedBytes > HOSTEL_PHOTO_TOTAL_LIMIT) {
          throw new Error('The selected photos would exceed the 100 MB total limit after compression.');
        }
        for (const file of preparedFiles) {
          status.textContent = `Uploading photo ${uploaded + 1} of ${files.length}…`;
          const payload = new FormData();
          payload.append('photo', file, file.name);
          await apiRequest(`/api/hostels/${encodeURIComponent(hostelId)}/photos`, {
            method: 'POST',
            body: payload,
          });
          uploaded += 1;
        }
      } catch (error) {
        uploadError = error.message;
      }
      input.value = '';
      const statusText = uploadError
        ? `Uploaded ${uploaded} of ${files.length} photos. ${uploadError}`
        : `${uploaded} photo${uploaded === 1 ? '' : 's'} uploaded successfully.`;
      try {
        await loadHostelPhotoManagement({ hostelId, text: statusText });
      } catch (error) {
        renderHostelPhotoManagement();
        const updatedManager = [...document.querySelectorAll('[data-hostel-photo-manager]')]
          .find(item => item.dataset.hostelId === hostelId);
        if (updatedManager) {
          updatedManager.querySelector('[data-hostel-photo-status]').textContent =
            `Gallery refresh failed: ${error.message}`;
        }
        showToast(`Could not refresh the photo gallery: ${error.message}`);
        return;
      }
      showToast(statusText);
      return;
    }

    const deleteHostelPhotoButton = event.target.closest('[data-delete-hostel-photo]');
    if (deleteHostelPhotoButton) {
      const hostelId = deleteHostelPhotoButton.dataset.deleteHostelPhoto;
      const photoId = deleteHostelPhotoButton.dataset.photoId;
      if (!window.confirm('Remove this photo from the hostel listing?')) return;
      deleteHostelPhotoButton.disabled = true;
      try {
        await apiRequest(`/api/hostels/${encodeURIComponent(hostelId)}/photos/${encodeURIComponent(photoId)}`, {
          method: 'DELETE',
        });
        await loadHostelPhotoManagement({ hostelId, text: 'Photo removed.' });
        showToast('Hostel photo removed.');
      } catch (error) {
        showToast(error.message);
        deleteHostelPhotoButton.disabled = false;
      }
      return;
    }

    const listingLocationButton = event.target.closest('[data-listing-use-location]');
    if (listingLocationButton) {
      const listingForm = listingLocationButton.closest('[data-public-listing-form]');
      const status = listingForm.querySelector('[data-listing-status]');
      if (!navigator.geolocation) {
        status.textContent = 'This device cannot share its location.';
        return;
      }
      listingLocationButton.disabled = true;
      status.textContent = 'Waiting for location permission…';
      navigator.geolocation.getCurrentPosition(
        position => {
          listingForm.elements.namedItem('latitude').value = position.coords.latitude.toFixed(6);
          listingForm.elements.namedItem('longitude').value = position.coords.longitude.toFixed(6);
          status.textContent = 'Coordinates filled. Use this only when the device is at the hostel.';
          listingLocationButton.disabled = false;
        },
        error => {
          status.textContent = error.code === error.PERMISSION_DENIED
            ? 'Location access is blocked. Allow it in your browser settings, or enter latitude and longitude manually.'
            : 'Could not get this device location.';
          listingLocationButton.disabled = false;
        },
        { enableHighAccuracy: true, timeout: 10000, maximumAge: 0 },
      );
      return;
    }

    const activityTypeButton = event.target.closest('[data-activity-type]');
    if (activityTypeButton) {
      state.activityType = activityTypeButton.dataset.activityType;
      state.activityPagination.offset = 0;
      await refreshDashboard();
      return;
    }

    const activityPageButton = event.target.closest('#activity-prev, #activity-next');
    if (activityPageButton) {
      const direction = activityPageButton.id === 'activity-prev' ? -1 : 1;
      state.activityPagination.offset = Math.max(
        0,
        state.activityPagination.offset + direction * state.activityPagination.limit,
      );
      await refreshDashboard();
      return;
    }

    const deleteOwnerButton = event.target.closest('[data-delete-owner]');
    if (deleteOwnerButton) {
      const ownerName = deleteOwnerButton.dataset.ownerName;
      if (!window.confirm(`Permanently delete ${ownerName} and all of their hostel data? This cannot be undone.`)) return;
      deleteOwnerButton.disabled = true;
      try {
        const deleted = await apiRequest(
          `/api/platform/owners/${encodeURIComponent(deleteOwnerButton.dataset.deleteOwner)}`,
          { method: 'DELETE' },
        );
        await refreshPlatformDashboard();
        showToast(`${ownerName} deleted (${deleted.deleted.hostels} hostel${deleted.deleted.hostels === 1 ? '' : 's'}, ${deleted.deleted.residents} resident${deleted.deleted.residents === 1 ? '' : 's'}).`);
      } catch (error) {
        showToast(error.message);
        deleteOwnerButton.disabled = false;
      }
    }

    const copyReferralButton = event.target.closest('[data-copy-referral]');
    if (copyReferralButton) {
      const status = $('#marketing-referral-status');
      try {
        await navigator.clipboard.writeText(copyReferralButton.dataset.code);
        status.textContent = `Copied ${copyReferralButton.dataset.code}.`;
      } catch {
        status.textContent = `Copy failed. Select ${copyReferralButton.dataset.code} and copy it manually.`;
      }
      status.hidden = false;
    }

    const deactivateReferralButton = event.target.closest('[data-deactivate-referral]');
    if (deactivateReferralButton) {
      if (!window.confirm('Deactivate this influencer referral code? It will no longer work for new signups.')) return;
      try {
        await apiRequest(
          `/api/platform/referral-codes/${encodeURIComponent(deactivateReferralButton.dataset.deactivateReferral)}/deactivate`,
          { method: 'POST', body: JSON.stringify({}) },
        );
        await refreshPlatformDashboard();
        $('#marketing-referral-status').textContent = 'Referral code deactivated.';
        $('#marketing-referral-status').hidden = false;
      } catch (error) {
        showToast(error.message);
      }
    }

    if (event.target.closest('#copy-owner-referral-code')) {
      const code = $('#owner-referral-code').textContent;
      const status = $('#owner-referral-copy-status');
      try {
        await navigator.clipboard.writeText(code);
        status.textContent = 'Referral code copied.';
      } catch {
        status.textContent = 'Copy failed. Select the code and copy it manually.';
      }
    }

    const editRoomNumberButton = event.target.closest('[data-edit-room-number]');
    if (editRoomNumberButton) {
      const tile = editRoomNumberButton.closest('.room-structure-tile');
      const form = tile.querySelector('[data-room-number-edit-form]');
      const input = form.querySelector('[name="room_number"]');
      editRoomNumberButton.hidden = true;
      editRoomNumberButton.setAttribute('aria-expanded', 'true');
      form.hidden = false;
      input.focus();
      input.select();
    }

    const cancelRoomNumberEditButton = event.target.closest('[data-cancel-room-number-edit]');
    if (cancelRoomNumberEditButton) {
      const tile = cancelRoomNumberEditButton.closest('.room-structure-tile');
      const form = cancelRoomNumberEditButton.closest('[data-room-number-edit-form]');
      const input = form.querySelector('[name="room_number"]');
      input.value = input.defaultValue;
      input.setCustomValidity('');
      form.hidden = true;
      const editButton = tile.querySelector('[data-edit-room-number]');
      editButton.hidden = false;
      editButton.setAttribute('aria-expanded', 'false');
    }

    const editRoomBedsButton = event.target.closest('[data-edit-room-beds]');
    if (editRoomBedsButton) {
      const tile = editRoomBedsButton.closest('.room-structure-tile');
      const form = tile.querySelector('[data-room-bed-count-form]');
      const input = form.querySelector('[name="share_count"]');
      editRoomBedsButton.hidden = true;
      editRoomBedsButton.setAttribute('aria-expanded', 'true');
      form.hidden = false;
      input.focus();
      input.select();
    }

    const cancelRoomBedsButton = event.target.closest('[data-cancel-room-beds]');
    if (cancelRoomBedsButton) {
      const tile = cancelRoomBedsButton.closest('.room-structure-tile');
      const form = cancelRoomBedsButton.closest('[data-room-bed-count-form]');
      const input = form.querySelector('[name="share_count"]');
      input.value = input.defaultValue;
      form.hidden = true;
      const editButton = tile.querySelector('[data-edit-room-beds]');
      editButton.hidden = false;
      editButton.setAttribute('aria-expanded', 'false');
    }

    const structureFloorTab = event.target.closest('[data-structure-floor-tab]');
    if (structureFloorTab) {
      const hostelId = structureFloorTab.dataset.hostelId;
      const floorId = structureFloorTab.dataset.floorId;
      const hostelCard = structureFloorTab.closest('.hostel-card');
      selectedStructureFloorIds.set(hostelId, floorId);
      hostelCard.querySelectorAll('[data-structure-floor-tab]').forEach(button => {
        button.setAttribute('aria-pressed', String(button.dataset.floorId === floorId));
      });
      hostelCard.querySelectorAll('[data-structure-floor-panel]').forEach(panel => {
        const selected = panel.dataset.floorId === floorId;
        panel.hidden = !selected;
        panel.classList.toggle('floor-panel-active', selected);
      });
    }

    const residentPageButton = event.target.closest('[data-resident-offset]');
    if (residentPageButton && !residentPageButton.disabled) {
      await loadResidentPage(Number(residentPageButton.dataset.residentOffset));
    }

    const exitedPageButton = event.target.closest('[data-exited-offset]');
    if (exitedPageButton && !exitedPageButton.disabled) {
      await loadExitedResidents(Number(exitedPageButton.dataset.exitedOffset));
    }

    const scheduledExitPageButton = event.target.closest('[data-scheduled-exit-offset]');
    if (scheduledExitPageButton && !scheduledExitPageButton.disabled) {
      await loadScheduledExits(Number(scheduledExitPageButton.dataset.scheduledExitOffset));
    }

    const floorCountButton = event.target.closest('[data-floor-count-change]');
    if (floorCountButton) {
      const floorCountInput = $('#layout-floor-count');
      floorCountInput.value = Math.max(0, Math.min(99, Number(floorCountInput.value) + Number(floorCountButton.dataset.floorCountChange)));
    }

    const removeRoomDraft = event.target.closest('[data-remove-room-draft]');
    if (removeRoomDraft) {
      platformSetupDraft.rooms.splice(Number(removeRoomDraft.dataset.removeRoomDraft), 1);
      renderLayoutDraft();
    }

    if (event.target.closest('[data-layout-wizard-back]')) {
      if (platformSetupDraft.step > 1) {
        platformSetupDraft.step -= 1;
        renderLayoutDraft();
      } else if (platformSetupDraft.ownerMode) {
        platformSetupDraft.step = 0;
        renderHostelStructure();
      } else {
        showPlatformStep('dashboard');
      }
    }

    if (event.target.closest('[data-layout-wizard-next]')) {
      platformSetupDraft.step = Math.min(4, platformSetupDraft.step + 1);
      renderLayoutDraft();
    }

    const layoutEditButton = event.target.closest('[data-toggle-layout-edit]');
    if (layoutEditButton) {
      const hostelId = layoutEditButton.dataset.toggleLayoutEdit;
      layoutEditHostelId = layoutEditHostelId === hostelId ? '' : hostelId;
      renderHostelStructure();
    }

    if (event.target.closest('[data-owner-start-layout]')) {
      const hostel = state.hostels.find(item => !item.floors.length);
      if (hostel) {
        platformSetupDraft = { hostelId: hostel.id, step: 1, rooms: [], ownerMode: true };
        renderPlatformSetupWizard(hostel, true);
      }
    }

    const platformHostelButton = event.target.closest('[data-select-platform-hostel]');
    if (platformHostelButton) {
      selectedPlatformHostelId = platformHostelButton.dataset.selectPlatformHostel;
      renderPlatformLayout(platformHostelButton.dataset.selectPlatformHostel);
      showPlatformStep('layout');
      $('#platform-layout-step').scrollIntoView({ behavior: 'smooth', block: 'start' });
    }

    const platformStepButton = event.target.closest('[data-platform-step]');
    if (platformStepButton && !platformStepButton.disabled) showPlatformStep(platformStepButton.dataset.platformStep);
    if (event.target.closest('[data-platform-back-to-dashboard]')) showPlatformStep('dashboard');

    if (event.target.closest('[data-finish-platform-layout]')) {
      selectedPlatformHostelId = '';
      platformSetupDraft = { hostelId: '', step: 5, rooms: [] };
      renderPlatformLayout('');
      $('#platform-client-form').reset();
      showPlatformStep('client');
      $('#client-name').focus();
      showToast('Layout complete. Ready to register the next client.');
    }

    const subscriptionReceivedButton = event.target.closest('[data-subscription-received]');
    if (subscriptionReceivedButton) {
      const subscriptionId = subscriptionReceivedButton.dataset.subscriptionReceived;
      try {
        await apiRequest(`/api/platform/subscriptions/${encodeURIComponent(subscriptionId)}/received`, {
          method: 'PATCH',
          body: JSON.stringify({}),
        });
        await refreshPlatformDashboard();
        showToast('Subscription payment marked as received.');
      } catch (error) {
        showToast(error.message);
      }
    }

    const joinButton = event.target.closest('.open-join');
    if (joinButton && !ownerLayoutNeedsSetup()) openJoinModal();

    if (event.target.closest('[data-open-registration]')) {
      closeJoinModal();
      setActiveView('registrations');
      $('#registration-whatsapp').focus();
    }

    if (event.target.closest('#create-registration-invite')) {
      const submit = $('#create-registration-invite');
      const whatsappInput = $('#registration-whatsapp');
      const consentInput = $('#registration-whatsapp-consent');
      whatsappInput.setCustomValidity('');
      if (!whatsappInput.reportValidity()) return;
      if (!consentInput.checked) {
        consentInput.setCustomValidity('Confirm that the joiner agreed to receive this WhatsApp invitation.');
        consentInput.reportValidity();
        return;
      }
      consentInput.setCustomValidity('');
      let recipient = whatsappInput.value.replace(/\D/g, '');
      if (recipient.startsWith('00')) recipient = recipient.slice(2);
      if (recipient.length === 10) recipient = `91${recipient}`;
      else if (recipient.startsWith('0') && recipient.length === 11) recipient = `91${recipient.slice(1)}`;
      if (recipient.length < 10 || recipient.length > 15) {
        whatsappInput.setCustomValidity('Enter a WhatsApp number with 10 to 15 digits.');
        whatsappInput.reportValidity();
        return;
      }
      submit.disabled = true;
      try {
        const invite = await apiRequest('/api/registration-invites', {
          method: 'POST',
          body: JSON.stringify({
            hostel_id: $('#registration-hostel-select').value,
            whatsapp_number: recipient,
            whatsapp_consent: consentInput.checked,
            expires_in_minutes: 10,
          }),
        });
        const link = new URL(invite.path, window.location.origin).toString();
        $('#registration-invite-url').value = link;
        $('#registration-invite-status').textContent = invite.whatsapp_status === 'submitted'
          ? 'Registration invitation submitted to WhatsApp automatically.'
          : `The registration link was created, but WhatsApp could not send it: ${invite.whatsapp_error}`;
        $('#registration-invite-result').hidden = false;
        consentInput.checked = false;
        whatsappInput.value = '';
        await refreshRegistrationWorkspace();
        showToast(invite.whatsapp_status === 'submitted'
          ? 'Registration invitation submitted to WhatsApp.'
          : 'Registration link created, but automatic WhatsApp sending failed.');
      } catch (error) {
        showToast(error.message);
      } finally {
        submit.disabled = false;
      }
    }

    if (event.target.closest('[data-copy-registration-link]')) {
      const linkInput = $('#registration-invite-url');
      try {
        await navigator.clipboard.writeText(linkInput.value);
        showToast('Registration link copied.');
      } catch {
        linkInput.focus();
        linkInput.select();
        showToast('Select the link and copy it.');
      }
    }

    const revokeInviteButton = event.target.closest('[data-revoke-registration-invite]');
    if (revokeInviteButton) {
      if (!window.confirm('Revoke this registration link? The joiner will no longer be able to submit it.')) return;
      try {
        await apiRequest(`/api/registration-invites/${encodeURIComponent(revokeInviteButton.dataset.revokeRegistrationInvite)}/revoke`, {
          method: 'POST',
          body: JSON.stringify({}),
        });
        await refreshRegistrationWorkspace();
        showToast('Registration link revoked.');
      } catch (error) {
        showToast(error.message);
      }
    }

    const residentDetailsButton = event.target.closest('[data-resident-details]');
    if (residentDetailsButton) {
      residentDetailsButton.disabled = true;
      try {
        const details = await apiRequest(`/api/residents/${encodeURIComponent(residentDetailsButton.dataset.residentDetails)}`);
        renderResidentDetails(details);
      } catch (error) {
        showToast(error.message);
      } finally {
        residentDetailsButton.disabled = false;
      }
    }

    if (event.target === residentDetailsModal || event.target.closest('[data-close-resident-details]')) {
      closeResidentDetailsModal();
    }
    if (event.target === joinModal || event.target.closest('[data-close]')) closeJoinModal();
    if (event.target.closest('.open-room-charges') && !ownerLayoutNeedsSetup()) openRoomChargesModal();
    if (event.target === roomChargesModal || event.target.closest('[data-close-room-charges]')) closeRoomChargesModal();

    const addRoomChargeSharingButton = event.target.closest('[data-add-room-charge-sharing]');
    if (addRoomChargeSharingButton) {
      const hostelId = addRoomChargeSharingButton.dataset.hostelId;
      const hostel = state.hostels.find(item => item.id === hostelId);
      const form = addRoomChargeSharingButton.closest('[data-room-charges-form]');
      const shareSelection = form?.querySelector('[data-room-charge-share-selection]');
      const shareCount = Number(shareSelection?.value);
      const extraShareCounts = state.roomChargeExtraShareCounts[hostelId] || [];
      const floorSections = form?.querySelectorAll('[data-room-charge-floor]');
      if (!hostel || !floorSections?.length || !shareSelection || !Number.isInteger(shareCount) || shareCount < 7 || shareCount > 20 || extraShareCounts.includes(shareCount)) {
        showToast('Choose an available sharing capacity between 7 and 20.');
        return;
      }
      const hostelRooms = hostel.floors.flatMap(floor => floor.rooms);
      const rateTypes = hostel.ac_type === 'ac' ? [['ac', 'AC']] : [['ac', 'AC'], ['non_ac', 'Non-AC']];
      state.roomChargeExtraShareCounts[hostelId] = [...extraShareCounts, shareCount];
      floorSections.forEach(section => {
        const floorType = section.dataset.roomChargeFloor;
        const fields = section.querySelector('.room-charge-fields');
        const rowMarkup = roomTypeChargeRowMarkup(hostel, hostelRooms, rateTypes, floorType, shareCount);
        const nextRow = [...fields.querySelectorAll('.room-charge-row')]
          .find(row => Number(row.dataset.shareCount) > shareCount);
        if (nextRow) nextRow.insertAdjacentHTML('beforebegin', rowMarkup);
        else fields.insertAdjacentHTML('beforeend', rowMarkup);
      });
      shareSelection.querySelector(`option[value="${shareCount}"]`)?.remove();
      shareSelection.value = '';
      addRoomChargeSharingButton.disabled = true;
      if (![...shareSelection.options].some(option => option.value)) {
        shareSelection.innerHTML = '<option value="">All capacities added</option>';
        shareSelection.disabled = true;
      }
    }

    const navButton = event.target.closest('[data-view]');
    const gotoButton = event.target.closest('[data-goto]');
    const destination = navButton?.dataset.view || gotoButton?.dataset.goto;
    if (destination) {
      if (!ownerLayoutNeedsSetup() || destination === 'rooms') setActiveView(destination);
      if (destination === 'resident-services') {
        try {
          await refreshResidentServices();
        } catch (error) {
          showToast(error.message);
        }
      }
      if (destination === 'photos') {
        try {
          await loadHostelPhotoManagement();
        } catch (error) {
          showToast(error.message);
        }
      }
      if (destination === 'scheduled-exits') await loadScheduledExits(0);
      if (destination === 'terms' && state.user?.role === 'admin') {
        await loadHostelTerms($('#hostel-terms-hostel').value);
      }
    }

    const confirmBookingButton = event.target.closest('[data-confirm-booking]');
    if (confirmBookingButton) {
      const booking = state.bookings?.find(item => item.id === confirmBookingButton.dataset.confirmBooking);
      if (!booking || !window.confirm(`Confirm ${booking.student_name} for Room ${booking.room_number}? This creates a resident record and marks the room occupied.`)) return;
      try {
        await apiRequest(`/api/bookings/confirm/${encodeURIComponent(booking.id)}`, {
          method: 'POST',
          body: JSON.stringify({}),
        });
        await refreshDashboard();
        showToast(`${booking.student_name} checked in to Room ${booking.room_number}.`);
      } catch (error) {
        showToast(error.message);
      }
    }

    const cancelBookingButton = event.target.closest('[data-cancel-booking]');
    if (cancelBookingButton) {
      const booking = state.bookings?.find(item => item.id === cancelBookingButton.dataset.cancelBooking);
      if (!booking || !window.confirm(`Cancel ${booking.student_name}'s visit? Room ${booking.room_number} will be released.`)) return;
      try {
        await apiRequest(`/api/bookings/${encodeURIComponent(booking.id)}`, { method: 'DELETE' });
        await refreshDashboard();
        showToast('Visit cancelled and room released.');
      } catch (error) {
        showToast(error.message);
      }
    }

    if (event.target.closest('#generate-qr')) {
      const hostelId = $('#qr-hostel-select').value;
      const hostel = state.hostels.find(item => item.id === hostelId);
      if (!hostel) return;
      const imageUrl = `/api/qr/${encodeURIComponent(hostelId)}`;
      try {
        const response = await fetch(imageUrl, { credentials: 'same-origin' });
        if (!response.ok) {
          const payload = await response.json().catch(() => null);
          throw new Error(payload?.detail || 'Could not generate the QR code.');
        }
        const imageBlob = await response.blob();
        const image = $('#qr-image');
        const imageDataUrl = await new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.addEventListener('load', () => {
            if (typeof reader.result !== 'string') {
              reject(new Error('Could not read the generated QR code.'));
              return;
            }
            resolve(reader.result);
          }, { once: true });
          reader.addEventListener('error', () => {
            reject(reader.error || new Error('Could not read the generated QR code.'));
          }, { once: true });
          reader.readAsDataURL(imageBlob);
        });
        image.src = imageDataUrl;
        $('#qr-hostel-name').textContent = hostel.name;
        $('#qr-download').href = `${imageUrl}?download=true`;
        $('#qr-empty').hidden = true;
        const card = $('#qr-card');
        card.hidden = false;
        card.classList.remove('qr-visible');
        requestAnimationFrame(() => card.classList.add('qr-visible'));
      } catch (error) {
        showToast(error.message);
      }
    }

    if (event.target.closest('#qr-print')) {
      document.body.classList.add('print-qr');
      window.addEventListener('afterprint', () => document.body.classList.remove('print-qr'), { once: true });
      window.print();
    }

    const platformDeleteRoomButton = event.target.closest('[data-platform-delete-room]');
    if (platformDeleteRoomButton) {
      const roomId = platformDeleteRoomButton.dataset.platformDeleteRoom;
      const hostel = state.platform?.hostels.find(item => item.floors.some(floor => floor.rooms.some(room => room.id === roomId)));
      const floor = hostel?.floors.find(item => item.rooms.some(room => room.id === roomId));
      const room = floor?.rooms.find(item => item.id === roomId);
      if (!room || !window.confirm(`Delete Room ${room.room_number} from ${hostel.name}, ${platformFloorLabel(floor, hostel.floors)}? Past resident and audit history will be retained.`)) return;
      try {
        await apiRequest(`/api/rooms/${encodeURIComponent(room.id)}`, { method: 'DELETE' });
        await refreshPlatformDashboard();
        showToast(`Room ${room.room_number} deleted from active availability.`);
      } catch (error) {
        showToast(error.message);
      }
    }

    const platformDeleteFloorButton = event.target.closest('[data-platform-delete-floor]');
    if (platformDeleteFloorButton) {
      const floorId = platformDeleteFloorButton.dataset.platformDeleteFloor;
      const hostel = state.platform?.hostels.find(item => item.floors.some(floor => floor.id === floorId));
      const floor = hostel?.floors.find(item => item.id === floorId);
      if (!floor || !window.confirm(`Delete ${platformFloorLabel(floor, hostel.floors)} from ${hostel.name}? Its rooms will be archived; resident and audit history will be retained.`)) return;
      try {
        const deleted = await apiRequest(`/api/platform/floors/${encodeURIComponent(floor.id)}`, { method: 'DELETE' });
        await refreshPlatformDashboard();
        showToast(`${platformFloorLabel(floor, hostel.floors)} deleted; ${deleted.rooms_archived} room(s) archived.`);
      } catch (error) {
        showToast(error.message);
      }
    }

    const ownerDeleteFloorButton = event.target.closest('[data-owner-delete-floor]');
    if (ownerDeleteFloorButton) {
      const floorId = ownerDeleteFloorButton.dataset.ownerDeleteFloor;
      const hostel = state.hostels.find(item => item.floors.some(floor => floor.id === floorId));
      const floor = hostel?.floors.find(item => item.id === floorId);
      if (!floor || !window.confirm(`Delete ${platformFloorLabel(floor, hostel.floors)} from ${hostel.name}? Its rooms will be archived and resident history retained.`)) return;
      try {
        const deleted = await apiRequest(`/api/floors/${encodeURIComponent(floor.id)}`, { method: 'DELETE' });
        await refreshDashboard();
        showToast(`${platformFloorLabel(floor, hostel.floors)} deleted; ${deleted.rooms_archived} room(s) archived.`);
      } catch (error) {
        showToast(error.message);
      }
    }

    const deleteRoomButton = event.target.closest('[data-delete-room]');
    if (deleteRoomButton) {
      const room = state.rooms.find(item => item.id === deleteRoomButton.dataset.deleteRoom);
      if (!room || !window.confirm(`Delete Room ${room.room_number} from ${room.hostel_name}, ${floorLabel(room.floor_number)}? It will be removed from active availability; past resident and audit history will be retained.`)) return;
      try {
        await apiRequest(`/api/rooms/${encodeURIComponent(room.id)}`, { method: 'DELETE' });
        await refreshDashboard();
        showToast(`Room ${room.room_number} deleted from active availability.`);
      } catch (error) {
        showToast(error.message);
      }
    }

    const deleteHostelButton = event.target.closest('[data-delete-hostel]');
    if (deleteHostelButton) {
      const hostel = state.hostels.find(item => item.id === deleteHostelButton.dataset.deleteHostel);
      if (!hostel || !window.confirm(`Delete ${hostel.name} from active availability? Its rooms will be archived and past resident/audit history retained.`)) return;
      try {
        await apiRequest(`/api/hostels/${encodeURIComponent(hostel.id)}`, { method: 'DELETE' });
        await refreshDashboard();
        showToast(`${hostel.name} deleted from active availability.`);
      } catch (error) {
        showToast(error.message);
      }
    }

    const checkoutButton = event.target.closest('[data-checkout]');
    const scheduleCheckoutButton = event.target.closest('[data-schedule-checkout]');
    if (scheduleCheckoutButton) {
      const resident = state.residents.find(item => item.id === scheduleCheckoutButton.dataset.scheduleCheckout);
      if (!resident) return;
      const now = new Date();
      const today = new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
      const plannedDate = window.prompt(
        `When will ${resident.name} leave?`,
        resident.planned_checkout_date || today,
      );
      if (!plannedDate) return;
      if (!/^\d{4}-\d{2}-\d{2}$/.test(plannedDate) || plannedDate < today) {
        showToast('Choose today or a future checkout date.');
        return;
      }
      try {
        await apiRequest(`/api/residents/${encodeURIComponent(resident.id)}/planned-checkout`, {
          method: 'PATCH',
          body: JSON.stringify({ planned_checkout_date: plannedDate }),
        });
        await refreshDashboard();
        await refreshScheduledExitsIfVisible();
        const profileError = await refreshResidentProfileIfOpen(resident.id);
        showToast(profileError
          ? `Checkout date saved, but the profile could not refresh: ${profileError}`
          : `${resident.name}'s bed is marked vacating from ${formatDate(plannedDate)}.`);
      } catch (error) {
        showToast(error.message);
      }
    }

    const cancelCheckoutButton = event.target.closest('[data-cancel-checkout]');
    if (cancelCheckoutButton) {
      const resident = state.residents.find(item => item.id === cancelCheckoutButton.dataset.cancelCheckout);
      if (!resident || !window.confirm(`Cancel the planned checkout for ${resident.name}?`)) return;
      try {
        await apiRequest(`/api/residents/${encodeURIComponent(resident.id)}/planned-checkout`, {
          method: 'PATCH',
          body: JSON.stringify({ planned_checkout_date: null }),
        });
        await refreshDashboard();
        await refreshScheduledExitsIfVisible();
        const profileError = await refreshResidentProfileIfOpen(resident.id);
        showToast(profileError
          ? `Planned checkout cancelled, but the profile could not refresh: ${profileError}`
          : `Planned checkout cancelled for ${resident.name}.`);
      } catch (error) {
        showToast(error.message);
      }
    }

    if (checkoutButton) {
      const resident = state.residents.find(item => item.id === checkoutButton.dataset.checkout);
      if (!resident) return;
      if (Number(resident.amount_due_paise) > 0) {
        showToast('Settle the outstanding balance or adjust it to zero before checkout.');
        return;
      }
      const refundMaxPaise = Math.max(0, Number(checkoutButton.dataset.refundMax || 0));
      const suggestedRefundPaise = Math.min(refundMaxPaise, Math.max(0, Number(checkoutButton.dataset.refundSuggested || 0)));
      const refundInput = window.prompt(
        `Enter the amount actually refunded to ${resident.name} in rupees (maximum ${formatCurrency(refundMaxPaise)}).`,
        (suggestedRefundPaise / 100).toFixed(2),
      );
      if (refundInput === null) return;
      const refundText = refundInput.trim();
      if (!/^\d+(?:\.\d{1,2})?$/.test(refundText)) {
        showToast('Enter a refund amount with up to two decimal places.');
        return;
      }
      const refundPaise = Math.round(Number(refundText) * 100);
      if (!Number.isSafeInteger(refundPaise) || refundPaise > refundMaxPaise) {
        showToast(`Refund cannot exceed ${formatCurrency(refundMaxPaise)} received.`);
        return;
      }
      const refundAmount = (refundPaise / 100).toFixed(2);
      const settlementSummary = refundPaise > 0
        ? `A refund of ${formatCurrency(refundPaise)} will be recorded as a negative payment.`
        : 'No refund will be recorded.';
      if (!window.confirm(`Check out ${resident.name} from ${resident.hostel_name}, ${floorLabel(resident.floor_number)}, Room ${resident.room}, Bed ${resident.bed_number}?\n\n${settlementSummary}\nThe bed will be freed.`)) return;
      try {
        const result = await apiRequest(`/api/residents/${encodeURIComponent(resident.id)}/checkout`, {
          method: 'POST',
          body: JSON.stringify({ refund_amount: refundAmount, settlement_confirmed: true }),
        });
        const profileIsOpen = !residentDetailsModal.hidden;
        await refreshDashboard();
        await refreshScheduledExitsIfVisible();
        if (profileIsOpen) closeResidentDetailsModal();
        if (!$('#exited-residents-section').hidden) await loadExitedResidents(0);
        showToast(`${resident.name} checked out. Bed ${resident.bed_number} is available.${result.refund_amount_paise ? ` ${formatCurrency(result.refund_amount_paise)} refund recorded.` : ''}`);
      } catch (error) {
        showToast(error.message);
      }
    }

    const consentButton = event.target.closest('[data-whatsapp-consent]');
    if (consentButton) {
      const resident = state.residents.find(item => item.id === consentButton.dataset.whatsappConsent);
      if (!resident) return;
      const enabled = !resident.whatsapp_opt_in;
      if (enabled && !window.confirm(`Confirm that ${resident.name} explicitly agreed to receive WhatsApp updates from the hostel? Only record opt-in if you have their permission.`)) return;
      consentButton.disabled = true;
      try {
        await apiRequest(`/api/residents/${encodeURIComponent(resident.id)}/whatsapp-consent`, {
          method: 'PATCH',
          body: JSON.stringify({ enabled }),
        });
        resident.whatsapp_opt_in = enabled;
        residentProfileActionsContainer.innerHTML = residentProfileActions(resident);
        residentProfileActionsContainer.querySelector('[data-whatsapp-consent]')?.focus();
        const optInCounts = state.summary.whatsapp_opt_in_by_hostel;
        optInCounts[resident.hostel_id] = Math.max(0, (optInCounts[resident.hostel_id] || 0) + (enabled ? 1 : -1));
        renderResidents();
        renderWhatsAppBroadcast();
        showToast(enabled ? `${resident.name} opted in to WhatsApp updates.` : `${resident.name} opted out of WhatsApp updates.`);
      } catch (error) {
        consentButton.disabled = false;
        showToast(error.message);
      }
    }

    const reminderButton = event.target.closest('[data-whatsapp]');
    if (reminderButton) {
      const resident = state.residents.find(item => item.id === reminderButton.dataset.whatsapp);
      if (resident?.payment_status === 'unpaid') openWhatsAppReminder(resident);
    }

    const paymentRemindersButton = event.target.closest('#send-payment-reminders');
    if (paymentRemindersButton) {
      paymentRemindersButton.disabled = true;
      paymentRemindersButton.textContent = 'Sending reminders...';
      try {
        const result = await apiRequest('/api/whatsapp/payment-reminders', {
          method: 'POST',
          body: JSON.stringify({}),
        });
        const summary = [
          `Sent ${result.sent_count} reminder${result.sent_count === 1 ? '' : 's'}`,
          result.skipped_count ? `skipped ${result.skipped_count} already reminded today or yesterday` : '',
          result.failed_count ? `${result.failed_count} failed` : '',
        ].filter(Boolean).join(' · ');
        const failureReason = result.failed_residents?.find(resident => resident.reason)?.reason;
        showToast(failureReason ? `${summary} · ${failureReason}` : summary);
      } catch (error) {
        showToast(error.message);
      } finally {
        renderResidents();
      }
    }

    const paidButton = event.target.closest('[data-mark-paid]');
    if (paidButton) {
      const resident = state.residents.find(item => item.id === paidButton.dataset.markPaid);
      if (!resident || resident.payment_status !== 'unpaid') return;
      try {
        await apiRequest(`/api/residents/${encodeURIComponent(resident.id)}/payment`, { method: 'POST' });
        await refreshDashboard();
        const profileError = await refreshResidentProfileIfOpen(resident.id);
        showToast(profileError
          ? `Payment was marked paid, but the profile could not refresh: ${profileError}`
          : `Payment marked as paid for ${resident.name}.`);
      } catch (error) {
        showToast(error.message);
      }
    }

    const balanceButton = event.target.closest('[data-set-balance]');
    if (balanceButton) {
      const resident = state.residents.find(item => item.id === balanceButton.dataset.setBalance);
      if (!resident || resident.payment_status !== 'unpaid') return;
      const currentBalance = resident.amount_due_paise > 0
        ? (resident.amount_due_paise / 100).toFixed(2)
        : '';
      const enteredBalance = window.prompt('Outstanding balance in INR', currentBalance);
      if (enteredBalance === null) return;
      const amountDue = Number(enteredBalance);
      if (!Number.isFinite(amountDue) || amountDue <= 0 || amountDue > 1000000) {
        showToast('Enter a balance greater than 0 and no more than ₹10,00,000.');
        return;
      }
      try {
        await apiRequest(`/api/residents/${encodeURIComponent(resident.id)}/payment`, {
          method: 'PATCH',
          body: JSON.stringify({ amount_due: amountDue }),
        });
        await refreshDashboard();
        const profileError = await refreshResidentProfileIfOpen(resident.id);
        showToast(profileError
          ? `Balance updated, but the profile could not refresh: ${profileError}`
          : `Balance updated for ${resident.name}.`);
      } catch (error) {
        showToast(error.message);
      }
    }

    if (event.target.closest('#logout-button')) {
      try {
        await apiRequest('/api/session/logout', { method: 'POST' });
      } catch (error) {
        showToast(error.message);
      }
      showLanding();
    }

    if (event.target.closest('#platform-logout-button')) {
      try {
        await apiRequest('/api/platform/session/logout', { method: 'POST' });
      } catch (error) {
        showToast(error.message);
      }
      showLanding();
    }
  });

  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    if (!residentDetailsModal.hidden) closeResidentDetailsModal();
    else if (!roomChargesModal.hidden) closeRoomChargesModal();
    else if (!joinModal.hidden) closeJoinModal();
  });

  const residentMenuDate = $('#resident-menu-date');
  if (residentMenuDate) {
    const localDate = new Date(Date.now() - new Date().getTimezoneOffset() * 60000);
    residentMenuDate.value = localDate.toISOString().slice(0, 10);
  }

  async function submitResidentServicePost(form, kind) {
    const values = Object.fromEntries(new FormData(form).entries());
    values.kind = kind;
    values.service_date = kind === 'menu' ? values.service_date : null;
    try {
      await apiRequest('/api/owner/resident-service-posts', {
        method: 'POST',
        body: JSON.stringify(values),
      });
      form.reset();
      if (kind === 'menu' && residentMenuDate) {
        const localDate = new Date(Date.now() - new Date().getTimezoneOffset() * 60000);
        residentMenuDate.value = localDate.toISOString().slice(0, 10);
        $('#resident-menu-title').value = 'Today’s menu';
      }
      await refreshResidentServices();
      showToast(kind === 'menu' ? 'Food menu published.' : 'Announcement published.');
    } catch (error) {
      showToast(error.message);
    }
  }

  $('#resident-menu-form').addEventListener('submit', event => {
    event.preventDefault();
    submitResidentServicePost(event.currentTarget, 'menu');
  });
  $('#resident-announcement-form').addEventListener('submit', event => {
    event.preventDefault();
    submitResidentServicePost(event.currentTarget, 'announcement');
  });

  document.addEventListener('submit', async event => {
    const form = event.target.closest('[data-owner-complaint-form]');
    if (!form) return;
    event.preventDefault();
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    try {
      await apiRequest(`/api/owner/resident-complaints/${encodeURIComponent(form.dataset.complaintId)}`, {
        method: 'PATCH',
        body: JSON.stringify({
          status: form.elements.status.value,
          owner_note: form.elements.owner_note.value,
        }),
      });
      await refreshResidentServices();
      showToast('Complaint updated.');
    } catch (error) {
      showToast(error.message);
      button.disabled = false;
    }
  });

  document.addEventListener('click', async event => {
    if (event.target.closest('#refresh-resident-services')) {
      try {
        await refreshResidentServices();
      } catch (error) {
        showToast(error.message);
      }
      return;
    }
    const deletePost = event.target.closest('[data-delete-service-post]');
    if (deletePost) {
      if (!window.confirm('Delete this resident menu or announcement?')) return;
      deletePost.disabled = true;
      try {
        await apiRequest(`/api/owner/resident-service-posts/${encodeURIComponent(deletePost.dataset.deleteServicePost)}`, {
          method: 'DELETE',
        });
        await refreshResidentServices();
        showToast('Resident post deleted.');
      } catch (error) {
        showToast(error.message);
        deletePost.disabled = false;
      }
      return;
    }
    const vacateAction = event.target.closest('[data-vacate-action]');
    if (vacateAction) {
      const form = vacateAction.closest('[data-owner-vacate-form]');
      if (!form) return;
      if (vacateAction.dataset.vacateAction === 'approved'
        && !window.confirm('Approve this vacate request and record the planned checkout date?')) return;
      vacateAction.disabled = true;
      try {
        await apiRequest(`/api/owner/resident-vacate-requests/${encodeURIComponent(vacateAction.dataset.vacateId)}`, {
          method: 'PATCH',
          body: JSON.stringify({
            status: vacateAction.dataset.vacateAction,
            owner_response: form.elements.owner_response.value,
          }),
        });
        await refreshResidentServices();
        showToast(vacateAction.dataset.vacateAction === 'approved' ? 'Vacate request approved.' : 'Vacate request declined.');
      } catch (error) {
        showToast(error.message);
        vacateAction.disabled = false;
      }
    }
  });

  async function initialize() {
    try {
      const platformSession = await apiRequest('/api/platform/session');
      platformCsrfToken = platformSession.csrf_token;
      await refreshPlatformDashboard();
      return;
    } catch {
      platformCsrfToken = '';
    }
    try {
      const session = await apiRequest('/api/session');
      csrfToken = session.csrf_token;
      if (session.user.onboarding_required) {
        window.location.replace('/owner/verify-email');
        return;
      }
      await refreshDashboard();
    } catch {
      showLanding();
    }
  }

  const installAppButton = $('#install-app-button');
  if (installAppButton) {
    const installedAsApp = window.matchMedia('(display-mode: standalone)').matches || window.navigator.standalone === true;
    installAppButton.hidden = installedAsApp;
    window.addEventListener('beforeinstallprompt', event => {
      event.preventDefault();
      deferredInstallPrompt = event;
    });
    window.addEventListener('appinstalled', () => {
      deferredInstallPrompt = null;
      installAppButton.hidden = true;
      showToast('Haven Hostel was added to your device.');
    });
    installAppButton.addEventListener('click', async () => {
      if (!deferredInstallPrompt) {
        const isAppleTouchDevice = /iphone|ipad|ipod/i.test(navigator.userAgent)
          || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
        showToast(isAppleTouchDevice
          ? 'In Safari, tap Share, then Add to Home Screen.'
          : 'Open your browser menu and choose Install app or Add to Home Screen.');
        return;
      }
      const installPrompt = deferredInstallPrompt;
      deferredInstallPrompt = null;
      try {
        await installPrompt.prompt();
        const result = await installPrompt.userChoice;
        if (result.outcome === 'accepted') {
          installAppButton.hidden = true;
          showToast('Haven Hostel was added to your device.');
        } else {
          showToast('You can install Haven Hostel later from your browser menu.');
        }
      } catch (error) {
        showToast(error.message || 'Could not start installation. Try your browser menu.');
      }
    });
  }

  $('#today-date').textContent = new Intl.DateTimeFormat('en-IN', {
    weekday: 'long', day: 'numeric', month: 'long', year: 'numeric',
  }).format(new Date());
  initialize();
})();