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
  const maxPhotoBytes = 10 * 1024 * 1024;
  const targetPhotoBytes = 1_700_000;

  async function compressPhoto(file) {
    if (file.type === 'application/pdf' || file.size <= targetPhotoBytes) return file;

    let bitmap;
    try {
      bitmap = await createImageBitmap(file);
    } catch {
      throw new Error(`Could not prepare ${file.name} for upload. Please choose a different photo.`);
    }

    try {
      let maxDimension = 2200;
      for (let resizePass = 0; resizePass < 4; resizePass += 1) {
        const scale = Math.min(1, maxDimension / Math.max(bitmap.width, bitmap.height));
        const canvas = document.createElement('canvas');
        canvas.width = Math.max(1, Math.round(bitmap.width * scale));
        canvas.height = Math.max(1, Math.round(bitmap.height * scale));
        const context = canvas.getContext('2d');
        if (!context) throw new Error('Photo processing is unavailable in this browser.');

        context.fillStyle = '#fff';
        context.fillRect(0, 0, canvas.width, canvas.height);
        context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);

        for (const quality of [0.88, 0.82, 0.76, 0.7, 0.64]) {
          const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg', quality));
          if (blob?.size <= targetPhotoBytes) {
            const name = `${file.name.replace(/\.[^.]+$/, '')}.jpg`;
            return new File([blob], name, { type: 'image/jpeg', lastModified: file.lastModified });
          }
        }
        maxDimension = Math.floor(maxDimension * 0.8);
      }
    } finally {
      bitmap.close();
    }

    throw new Error(`Could not reduce ${file.name} enough to upload. Please choose a smaller photo.`);
  }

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
    const image = preview.querySelector('img');
    image.removeAttribute('src');
    image.hidden = false;
    preview.querySelector('span').textContent = 'Check that this is the correct file before submitting.';
    preview.hidden = true;
  }

  function updateUploadSizeWarning(input) {
    const warning = form.querySelector(`[data-upload-size-warning-for="${input.id}"]`);
    const file = input.files[0];
    if (file && file.size > maxPhotoBytes) {
      const text = `${input.labels[0].textContent.trim()} exceeds 10 MB. Choose a smaller file to continue.`;
      warning.textContent = text;
      warning.hidden = false;
      input.setCustomValidity(text);
      return false;
    }
    warning.textContent = '';
    warning.hidden = true;
    input.setCustomValidity('');
    return true;
  }

  for (const input of form.querySelectorAll('input[type="file"]')) {
    const preview = form.querySelector(`[data-photo-preview-for="${input.id}"]`);
    input.addEventListener('change', () => {
      clearPhotoPreview(input, preview);
      const file = input.files[0];
      if (!updateUploadSizeWarning(input)) return;
      if (file?.type === 'application/pdf') {
        preview.querySelector('img').hidden = true;
        preview.querySelector('span').textContent = 'PDF selected. The owner can download it after review.';
        preview.hidden = false;
        return;
      }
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
      updateUploadSizeWarning(input);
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
    if (response.status === 413) {
      return 'The selected files are too large to upload. Please choose smaller files and try again.';
    }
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
    const photoInputs = [...form.querySelectorAll('input[type="file"]')];
    for (const input of photoInputs) {
      if (!updateUploadSizeWarning(input)) {
        input.reportValidity();
        return;
      }
    }
    submit.disabled = true;
    const submitLabel = submit.textContent;
    message.hidden = true;
    try {
      showMessage('Preparing photos for upload…');
      const preparedPhotos = await Promise.all(photoInputs.map(async input => {
        const file = input.files[0];
        return file ? [input, await compressPhoto(file)] : null;
      }));
      const body = new FormData(form);
      for (const preparedPhoto of preparedPhotos) {
        if (preparedPhoto) {
          const [input, file] = preparedPhoto;
          body.set(input.name, file, file.name);
        }
      }
      body.set('consent', 'true');
      showMessage('Submitting your registration…');
      submit.textContent = 'Submitting…';
      const response = await fetch(`/api/join/${encodeURIComponent(token)}`, { method: 'POST', body });
      if (!response.ok) throw new Error(await responseError(response));
      form.reset();
      updateConditionalFields();
      clearPhotoPreviews();
      form.hidden = true;
      showMessage('Your registration was submitted. The hostel owner will review it and arrange your room and check-in if approved. Contact the hostel owner directly if you need an update; no fixed response time is promised.');
    } catch (error) {
      showMessage(error instanceof Error ? error.message : 'The request could not be completed.', true);
    } finally {
      submit.textContent = submitLabel;
      submit.disabled = false;
    }
  });

  updateConditionalFields();
  loadInvitation();
})();
