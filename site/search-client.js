export function searchClient(base, total, read) {
  let worker;
  let counter = 0;
  let idle;
  const pending = new Map();
  function start() {
    worker = new Worker(new URL('./search-worker.js', import.meta.url), {type: 'module'});
    worker.onmessage = ({data: {id, positions, error}}) => {
      const {resolve, reject} = pending.get(id);
      pending.delete(id);
      if (!pending.size) {
        idle = setTimeout(() => {
          worker.terminate();
          worker = null;
        }, 120_000);
      }
      if (error) reject(Error(error));
      else resolve(positions);
    };
    worker.onerror = () => {
      clearTimeout(idle);
      for (const {reject} of pending.values()) reject(Error('Search worker failed'));
      pending.clear();
      worker.terminate();
      worker = null;
    };
  }
  async function run(filter, extra) {
    if (typeof Worker === 'undefined') {
      const {findPositions} = await import('./search.js');
      return findPositions(total, filter, extra, read);
    }
    clearTimeout(idle);
    if (!worker) start();
    return new Promise((resolve, reject) => {
      const id = ++counter;
      pending.set(id, {resolve, reject});
      worker.postMessage({id, base, total, filter, extra});
    });
  }
  // Paging and random selection reuse the last match set until the query or generation changes.
  let lastKey;
  let lastResult;
  return (filter, extra) => {
    const key = JSON.stringify([filter, extra]);
    if (lastKey !== key) {
      lastKey = key;
      lastResult = run(filter, extra).catch(error => {
        if (lastKey === key) lastKey = undefined;
        throw error;
      });
    }
    return lastResult;
  };
}
