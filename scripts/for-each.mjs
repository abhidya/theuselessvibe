/** Run stateful checks in order, without queuing every operation up front. */
export async function forEachSequential(items, visit) {
  const iterator = items[Symbol.iterator]();
  async function next() {
    const item = iterator.next();
    if (item.done) return;
    await visit(item.value);
    return next();
  }
  await next();
}
