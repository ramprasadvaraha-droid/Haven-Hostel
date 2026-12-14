(() => {
  const $ = selector => document.querySelector(selector);
  const form = $('#guest-search-form');
  const results = $('#hostel-results');
  const status = $('#results-status');
  const count = $('#results-count');
  const locationHelp = $('#location-help');
  const radiusField = $('#radius-field');
  let guestCoordinates = null;
  let deferredInstallPrompt = null;
  let searchController = null;

  function escapeHTML(value) {
    return String(value ?? '').replace(/[&<>"']/g, character => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    })[character]);
  }

  function renderHostels(hostels) {
    if (!hostels.length) {
      results.replaceChildren();
      status.textContent = 'No hostels match this search yet. Try another area or increase the distance.';
      count.textContent = '';
      return;
    }
    status.textContent = '';
    count.textContent = `${hostels.length} hostel${hostels.length === 1 ? '' : 's'}`;
    results.innerHTML = hostels.map(hostel => {
      const options = hostel.room_options.map(option => {
        const price = option.rent === null ? 'Contact for price' : `₹${Number(option.rent).toLocaleString('en-IN')} / month`;
        return `<li><span>${option.sharing} sharing · ${option.available_beds} bed${option.available_beds === 1 ? '' : 's'}</span><strong>${price}</strong></li>`;
      }).join('');
      const digits = String(hostel.contact_phone || '').replace(/\D/g, '');
      const message = encodeURIComponent(`Hi, I found ${hostel.name} on Haven Hostel Finder. Please share current availability.`);
      const whatsapp = digits
        ? `<a href="https://wa.me/${encodeURIComponent(digits)}?text=${message}" target="_blank" rel="noopener noreferrer">WhatsApp owner</a>`
        : '';
      const distance = hostel.distance_km === null ? '' : `<span class="distance-badge">${hostel.distance_km} km away</span>`;
      const photos = (hostel.photos || []).map((url, index) =>
        `<img src="${escapeHTML(url)}" alt="${escapeHTML(hostel.name)} photo ${index + 1}" loading="lazy" decoding="async">`
      ).join('');
      const gallery = photos
        ? `<div class="hostel-photo-gallery" role="group" aria-label="Photos of ${escapeHTML(hostel.name)}">${photos}</div>`
        : '';
      return `<article class="hostel-card"><div class="hostel-card-head"><div><h3>${escapeHTML(hostel.name)}</h3><p class="hostel-area">${escapeHTML(hostel.area)}</p></div>${distance}</div>${gallery}<p class="hostel-availability">${hostel.available_beds} bed${hostel.available_beds === 1 ? '' : 's'} currently available</p><ul class="room-options">${options}</ul><div class="hostel-actions">${whatsapp}<a class="secondary" href="tel:${escapeHTML(hostel.contact_phone)}">Call owner</a></div></article>`;
    }).join('');
  }

  async function searchHostels(event) {
    if (event) event.preventDefault();
    if (searchController) searchController.abort();
    searchController = new AbortController();
    const params = new URLSearchParams();
    const query = $('#guest-location').value.trim();
    const sharing = $('#guest-sharing').value;
    const budget = $('#guest-budget').value;
    if (query) params.set('q', query);
    if (sharing) params.set('sharing', sharing);
    if (budget) params.set('max_rent', budget);
    if (guestCoordinates) {
      params.set('latitude', String(guestCoordinates.latitude));
      params.set('longitude', String(guestCoordinates.longitude));
      params.set('radius_km', $('#guest-radius').value);
    }
    status.textContent = 'Finding hostels…';
    count.textContent = '';
    try {
      const response = await fetch(`/api/guest/hostels?${params}`, {
        cache: 'no-store',
        signal: searchController.signal,
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) throw new Error(payload?.detail || 'Could not load hostels. Try again.');
      renderHostels(payload.hostels || []);
    } catch (error) {
      if (error.name === 'AbortError') return;
      results.replaceChildren();
      count.textContent = '';
      status.textContent = error.message;
    }
  }

  form.addEventListener('submit', searchHostels);
  $('#use-location').addEventListener('click', () => {
    if (!navigator.geolocation) {
      locationHelp.textContent = 'This browser cannot share location. Search by city, area, or pincode instead.';
      return;
    }
    locationHelp.textContent = 'Waiting for location permission…';
    navigator.geolocation.getCurrentPosition(
      position => {
        guestCoordinates = {
          latitude: position.coords.latitude,
          longitude: position.coords.longitude,
        };
        radiusField.hidden = false;
        locationHelp.textContent = 'Showing published hostels near your location. Your coordinates are used only for this search.';
        searchHostels();
      },
      error => {
        guestCoordinates = null;
        radiusField.hidden = true;
        locationHelp.textContent = error.code === error.PERMISSION_DENIED
          ? 'Location permission was declined. Search by city, area, or pincode instead.'
          : 'Could not get your location. Search by city, area, or pincode instead.';
      },
      { enableHighAccuracy: false, timeout: 10000, maximumAge: 300000 },
    );
  });

  const installButton = $('#install-guest-app');
  window.addEventListener('beforeinstallprompt', event => {
    event.preventDefault();
    deferredInstallPrompt = event;
    installButton.hidden = false;
  });
  installButton.addEventListener('click', async () => {
    if (!deferredInstallPrompt) {
      locationHelp.textContent = 'Use your browser menu to install Haven Hostel Finder.';
      return;
    }
    await deferredInstallPrompt.prompt();
    deferredInstallPrompt = null;
    installButton.hidden = true;
  });
  window.addEventListener('appinstalled', () => {
    installButton.hidden = true;
    deferredInstallPrompt = null;
  });
  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/guest/service-worker.js', { scope: '/guest/' })
      .catch(error => console.error('Guest app offline setup failed:', error));
  }
  searchHostels();
})();
