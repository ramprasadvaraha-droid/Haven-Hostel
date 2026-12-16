importScripts('/static/vendor/ssim-5.0.1.js');

let reference;

self.addEventListener('message', event => {
  const { id, action, width, height, data } = event.data;
  try {
    if (action === 'reference') {
      reference = { width, height, data };
      self.postMessage({ id });
      return;
    }
    if (action !== 'compare' || !reference) {
      throw new Error('Image quality comparison is not ready.');
    }
    if (width !== reference.width || height !== reference.height) {
      throw new Error('Image dimensions do not match.');
    }
    const comparison = self.ssim.ssim(reference, { width, height, data }, {
      ssim: 'gaussian',
      downsample: 'wang',
      maxSize: 1536,
      map: false,
    });
    self.postMessage({ id, score: comparison.mssim });
  } catch (error) {
    self.postMessage({ id, error: error.message || 'Image quality comparison failed.' });
  }
});
