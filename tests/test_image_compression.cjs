const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const { Blob, File } = require('node:buffer');

const helperSource = fs.readFileSync(
  path.join(__dirname, '..', 'static', 'image-compression.js'),
  'utf8',
);

function createHelper({ score = 1, compressionError = null, transparent = false } = {}) {
  const state = { compressionCalls: 0 };
  class MockWorker {
    constructor() {
      this.listeners = { message: new Set(), error: new Set() };
    }

    addEventListener(type, listener) {
      this.listeners[type].add(listener);
    }

    removeEventListener(type, listener) {
      this.listeners[type].delete(listener);
    }

    postMessage(message) {
      const data = message.action === 'compare'
        ? { id: message.id, score }
        : { id: message.id };
      queueMicrotask(() => this.listeners.message.forEach(listener => listener({ data })));
    }

    terminate() {}
  }

  const context = {
    Blob,
    File,
    URL,
    Worker: MockWorker,
    console: { warn() {} },
    window: { location: { origin: 'https://haven.test' } },
    createImageBitmap: async () => ({ width: 16, height: 16, close() {} }),
    document: {
      createElement: () => ({
        getContext: () => ({
          drawImage() {},
          getImageData: () => {
            const data = new Uint8ClampedArray(16 * 16 * 4).fill(127);
            if (!transparent) {
              for (let index = 3; index < data.length; index += 4) data[index] = 255;
            }
            return { data };
          },
        }),
      }),
    },
  };
  context.window.imageCompression = async (file, options) => {
    state.compressionCalls += 1;
    if (compressionError) throw compressionError;
    return new File([new Uint8Array(900_000)], file.name, { type: options.fileType });
  };
  vm.runInNewContext(helperSource, context);
  return { prepare: context.window.prepareImageForUpload, state };
}

test('uses a smaller candidate when SSIM meets the threshold', async () => {
  const { prepare } = createHelper({ score: 0.995 });
  const original = new File([new Uint8Array(2_000_000)], 'photo.jpg', { type: 'image/jpeg' });

  const prepared = await prepare(original);

  assert.ok(prepared.size < original.size);
  assert.equal(prepared.name, original.name);
});

test('converts an opaque PNG only when the compressed JPEG passes SSIM', async () => {
  const { prepare } = createHelper({ score: 0.995 });
  const original = new File([new Uint8Array(2_000_000)], 'scan.png', { type: 'image/png' });

  const prepared = await prepare(original);

  assert.equal(prepared.type, 'image/jpeg');
  assert.equal(prepared.name, 'scan.jpg');
  assert.ok(prepared.size < original.size);
});

test('retains the original when quality validation fails or cannot run', async t => {
  const original = new File([new Uint8Array(2_000_000)], 'photo.jpg', { type: 'image/jpeg' });

  await t.test('candidate is below the SSIM threshold', async () => {
    const { prepare } = createHelper({ score: 0.98 });
    assert.equal(await prepare(original), original);
  });

  await t.test('compression throws', async () => {
    const { prepare } = createHelper({ compressionError: new Error('compression failed') });
    assert.equal(await prepare(original), original);
  });
});

test('leaves PDFs, transparent PNGs, and small images untouched', async () => {
  const { prepare, state } = createHelper();
  const smallImage = new File([new Uint8Array(100)], 'small.jpg', { type: 'image/jpeg' });
  const pdf = new File([new Uint8Array(2_000_000)], 'identity.pdf', { type: 'application/pdf' });
  const transparentPng = new File([new Uint8Array(2_000_000)], 'transparent.png', { type: 'image/png' });

  assert.equal(await prepare(smallImage), smallImage);
  assert.equal(await prepare(pdf), pdf);
  assert.equal(await createHelper({ transparent: true }).prepare(transparentPng), transparentPng);
  assert.equal(state.compressionCalls, 0);
});
