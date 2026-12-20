import {findPositions} from './search.js';

const cache = new Map();
self.onmessage = async ({data: {id, base, total, filter, extra}}) => {
  function read(name) {
    if (!cache.has(name)) {
      const pending = fetch(new URL(name + '.json', base)).then(async response => {
        if (!response.ok) throw Error(String(response.status));
        const bytes = await response.arrayBuffer();
        if (bytes.byteLength > 67_108_864) throw Error('Oversize search file');
        return JSON.parse(new TextDecoder().decode(bytes));
      });
      cache.set(name, pending);
      pending.catch(() => cache.delete(name));
    }
    return cache.get(name);
  }
  try {
    const positions = new Uint32Array(await findPositions(total, filter, extra, read));
    self.postMessage({id, positions}, [positions.buffer]);
  } catch (error) {
    self.postMessage({id, error: error.message});
  }
};
