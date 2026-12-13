(() => {
  const form = document.querySelector('#registration-form');
  const message = document.querySelector('#registration-message');
  const submit = form.querySelector('button[type="submit"]');
  const token = window.location.pathname.split('/').pop();
  const emergencyContact = form.querySelector('[name="emergency_contact"]');
  const emergencyRelationship = form.querySelector('[name="emergency_contact_relationship"]');
  const emergencyRelationshipField = form.querySelector('#emergency-relationship-field');
  const purpose = form.querySelector('[name="purpose_of_stay"]');
  const purposeOther = form.querySelector('[name="purpose_other"]');
  const purposeOtherField = form.querySelector('#purpose-other-field');

  function updateConditionalFields() {
    const hasEmergencyContact = Boolean(emergencyContact.value.trim());
    emergencyRelationshipField.hidden = !hasEmergencyContact;
    emergencyRelationship.required = hasEmergencyContact;
    if (!hasEmergencyContact) emergencyRelationship.value = '';
    const hasOtherPurpose = purpose.value === 'Other';
    purposeOtherField.hidden = !hasOtherPurpose;
    purposeOther.required = hasOtherPurpose;
    if (!hasOtherPurpose) purposeOther.value = '';
  }

  function clearPhotoPreview(input, preview) {
    preview.querySelector('img').removeAttribute('src');
    preview.hidden = true;
  }

  for (const input of form.querySelectorAll('input[type="file"]')) {
    const preview = form.querySelector(`[data-photo-preview-for="${input.id}"]`);
    input.addEventListener('change', () => {
      clearPhotoPreview(input, preview);
      const file = input.files[0];
      if (!file || !['image/jpeg', 'image/png', 'image/webp'].includes(file.type)) return;
      const reader = new FileReader();
      reader.addEventListener('load', () => {
        if (input.files[0] !== file || typeof reader.result !== 'string') return;
        preview.querySelector('img').src = reader.result;
        preview.hidden = false;
      }, { once: true });
      reader.addEventListener('error', () => {
        if (input.files[0] === file) {
          showMessage(`Could not preview ${input.labels[0].textContent}.`, true);
        }
      }, { once: true });
      reader.readAsDataURL(file);
    });
  }

  function clearPhotoPreviews() {
    for (const input of form.querySelectorAll('input[type="file"]')) {
      clearPhotoPreview(input, form.querySelector(`[data-photo-preview-for="${input.id}"]`));
    }
  }

  emergencyContact.addEventListener('input', updateConditionalFields);
  purpose.addEventListener('change', updateConditionalFields);
  form.querySelector('[name="terms_accepted"]').addEventListener('invalid', () => {
    form.querySelector('.terms-section').open = true;
  });

  function showMessage(text, isError = false) {
    message.textContent = text;
    message.classList.toggle('error', isError);
    message.hidden = false;
  }

  async function responseError(response) {
    const payload = await response.json().catch(() => null);
    return payload?.detail || 'The request could not be completed.';
  }

  async function loadInvitation() {
    try {
      const response = await fetch(`/api/join/${encodeURIComponent(token)}`, { cache: 'no-store' });
      if (!response.ok) throw new Error(await responseError(response));
      const invitation = await response.json();
      document.querySelector('#hostel-name').textContent = invitation.hostel_name;
      document.querySelector('#registration-terms-content').textContent = invitation.terms_text;
      form.querySelector('[name="terms_version"]').value = invitation.terms_version;
      form.hidden = false;
    } catch (error) {
      showMessage(error.message, true);
    }
  }

  form.addEventListener('submit', async event => {
    event.preventDefault();
    for (const input of form.querySelectorAll('input[type="file"]')) {
      if (input.files[0]?.size > 5 * 1024 * 1024) {
        showMessage(`${input.labels[0].textContent} must be 5 MB or smaller.`, true);
        return;
      }
    }
    submit.disabled = true;
    message.hidden = true;
    const body = new FormData(form);
    body.set('consent', 'true');
    try {
      const response = await fetch(`/api/join/${encodeURIComponent(token)}`, { method: 'POST', body });
      if (!response.ok) throw new Error(await responseError(response));
      form.reset();
      updateConditionalFields();
      clearPhotoPreviews();
      form.hidden = true;
      showMessage('Your registration was submitted. The hostel owner will review it and arrange your room and check-in if approved. Contact the hostel owner directly if you need an update; no fixed response time is promised.');
    } catch (error) {
      showMessage(error.message, true);
    } finally {
      submit.disabled = false;
    }
  });

  updateConditionalFields();
  loadInvitation();
})();
