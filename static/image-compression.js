(() => {
  const MINIMUM_FILE_SIZE = 1_700_000;
  const MINIMUM_SSIM = 0.99;
  const MINIMUM_TARGET_FACTOR = 0.1;
  const MAX_COMPRESSION_ATTEMPTS = 6;
  const MAX_IMAGE_PIXELS = 12_000_000;
  let requestId = 0;

  function report(onStatus, message) {
    if (typeof onStatus === 'function') onStatus(message);
  }

  async function readPixels(file) {
    const bitmap = await createImageBitmap(file);
    try {
      if (bitmap.width * bitmap.height > MAX_IMAGE_PIXELS) {
        throw new Error('Image dimensions are too large to validate safely in this browser.');
      }
      const canvas = document.createElement('canvas');
      canvas.width = bitmap.width;
      canvas.height = bitmap.height;
      const context = canvas.getContext('2d', { willReadFrequently: true });
      if (!context) throw new Error('Image quality validation is unavailable in this browser.');
      context.drawImage(bitmap, 0, 0);
      return context.getImageData(0, 0, bitmap.width, bitmap.height);
    } finally {
      bitmap.close();
    }
  }

  function workerRequest(worker, action, payload, transfer = []) {
    return new Promise((resolve, reject) => {
      const id = ++requestId;
      const cleanup = () => {
        worker.removeEventListener('message', onMessage);
        worker.removeEventListener('error', onError);
      };
      const onMessage = event => {
        if (event.data.id !== id) return;
        cleanup();
        if (event.data.error) reject(new Error(event.data.error));
        else resolve(event.data);
      };
      const onError = event => {
        cleanup();
        reject(event.error || new Error('Image quality validation failed.'));
      };
      worker.addEventListener('message', onMessage);
      worker.addEventListener('error', onError);
      worker.postMessage({ id, action, ...payload }, transfer);
    });
  }

  function megabytes(bytes) {
    return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  }

  function hasTransparency(imageData) {
    for (let index = 3; index < imageData.data.length; index += 4) {
      if (imageData.data[index] < 255) return true;
    }
    return false;
  }

  async function prepareImageForUpload(file, onStatus) {
    if (!(file instanceof File)
      || !['image/jpeg', 'image/png', 'image/webp'].includes(file.type)
      || file.size <= MINIMUM_FILE_SIZE) {
      return file;
    }

    let worker;
    try {
      if (typeof window.imageCompression !== 'function' || typeof Worker === 'undefined') {
        throw new Error('Local image compression is unavailable.');
      }
      report(onStatus, `Checking a high-quality smaller version of ${file.name} on this device…`);
      const originalPixels = await readPixels(file);
      if (file.type === 'image/png' && hasTransparency(originalPixels)) {
        report(onStatus, `Keeping transparent PNG ${file.name} unchanged.`);
        return file;
      }
      worker = new Worker('/static/image-quality-worker.js');
      await workerRequest(worker, 'reference', {
        width: originalPixels.width,
        height: originalPixels.height,
        data: originalPixels.data,
      }, [originalPixels.data.buffer]);

      let bestFile = file;
      let bestScore = 1;
      let lowerFactor = MINIMUM_TARGET_FACTOR;
      let upperFactor = 1;
      let targetFactor = 0.5;
      const outputType = file.type === 'image/png' ? 'image/jpeg' : file.type;
      const originalMegabytes = file.size / (1024 * 1024);
      for (let attempt = 0; attempt < MAX_COMPRESSION_ATTEMPTS; attempt += 1) {
        report(onStatus, `Testing a smaller version of ${file.name}…`);
        const candidate = await window.imageCompression(file, {
          maxSizeMB: originalMegabytes * targetFactor,
          fileType: outputType,
          initialQuality: 0.95,
          maxIteration: 5,
          alwaysKeepResolution: true,
          useWebWorker: true,
          libURL: new URL('/static/vendor/browser-image-compression-2.0.2.js', window.location.origin).href,
        });
        if (!(candidate instanceof Blob) || candidate.type !== outputType || candidate.size >= bestFile.size) {
          lowerFactor = targetFactor;
        } else {
          const candidatePixels = await readPixels(candidate);
          if (candidatePixels.width !== originalPixels.width || candidatePixels.height !== originalPixels.height) {
            report(onStatus, `Image dimensions changed during compression; keeping the best validated version of ${file.name}.`);
            break;
          }
          const comparison = await workerRequest(worker, 'compare', {
            width: candidatePixels.width,
            height: candidatePixels.height,
            data: candidatePixels.data,
          }, [candidatePixels.data.buffer]);
          if (!Number.isFinite(comparison.score) || comparison.score < MINIMUM_SSIM) {
            lowerFactor = targetFactor;
          } else {
            bestScore = comparison.score;
            const name = outputType === file.type
              ? file.name
              : `${file.name.replace(/\.[^.]+$/, '')}.jpg`;
            bestFile = new File([candidate], name, { type: outputType, lastModified: file.lastModified });
            upperFactor = targetFactor;
          }
        }

        if (upperFactor - lowerFactor < 0.025) break;
        targetFactor = (lowerFactor + upperFactor) / 2;
      }

      if (bestFile === file) {
        report(onStatus, `No smaller version of ${file.name} met the SSIM ${MINIMUM_SSIM} threshold; keeping the original.`);
        return file;
      }
      report(onStatus, `Using ${megabytes(bestFile.size)} for ${file.name} (SSIM ${bestScore.toFixed(3)}).`);
      return bestFile;
    } catch (error) {
      console.warn('Local image compression was skipped; the original will be uploaded.', error);
      report(onStatus, `Could not validate compression for ${file.name}; keeping the original.`);
      return file;
    } finally {
      if (worker) worker.terminate();
    }
  }

  window.prepareImageForUpload = prepareImageForUpload;
})();
