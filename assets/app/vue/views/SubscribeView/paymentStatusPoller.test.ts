import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { createPaymentStatusPoller } from './paymentStatusPoller';
import type { PaymentStatusResult } from './types';

class FakeDocument extends EventTarget {
  hidden = false;

  setHidden(hidden: boolean) {
    this.hidden = hidden;
    this.dispatchEvent(new Event('visibilitychange'));
  }
}

const setup = (results: PaymentStatusResult[], options = {}) => {
  const doc = new FakeDocument();
  const checkStatus = vi.fn(async () => results.shift() ?? 'pending');
  const onStop = vi.fn();
  const onConsecutiveErrors = vi.fn();
  const poller = createPaymentStatusPoller({
    checkStatus,
    onStop,
    onConsecutiveErrors,
    initialDelayMs: 1000,
    maxDelayMs: 4000,
    backoffFactor: 2,
    totalMs: 20000,
    doc: doc as unknown as Document,
    ...options,
  });
  return { doc, checkStatus, onStop, onConsecutiveErrors, poller };
};

describe('createPaymentStatusPoller', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('does not check until started', async () => {
    const { checkStatus } = setup([]);
    await vi.advanceTimersByTimeAsync(60000);
    expect(checkStatus).not.toHaveBeenCalled();
  });

  it('backs off exponentially up to the max delay', async () => {
    const { checkStatus, poller } = setup([]);
    poller.start();

    // Delays: 1000, 2000, 4000, 4000.
    await vi.advanceTimersByTimeAsync(999);
    expect(checkStatus).toHaveBeenCalledTimes(0);
    await vi.advanceTimersByTimeAsync(1);
    expect(checkStatus).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(2000);
    expect(checkStatus).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(4000);
    expect(checkStatus).toHaveBeenCalledTimes(3);
    await vi.advanceTimersByTimeAsync(4000);
    expect(checkStatus).toHaveBeenCalledTimes(4);
  });

  it('stops with timed-out once the total wait is used up', async () => {
    const { checkStatus, onStop, poller } = setup([]);
    poller.start();

    // 1000 + 2000 + 4000 + 4000 + 4000 + 4000 + 1000 (remainder) = 20000.
    await vi.advanceTimersByTimeAsync(20000);
    expect(checkStatus).toHaveBeenCalledTimes(7);
    expect(onStop).toHaveBeenCalledWith('timed-out');

    await vi.advanceTimersByTimeAsync(60000);
    expect(checkStatus).toHaveBeenCalledTimes(7);
  });

  it.each(['done', 'session-lost', 'no-transaction'] as const)('stops on %s', async (result) => {
    const { checkStatus, onStop, poller } = setup(['pending', result]);
    poller.start();

    await vi.advanceTimersByTimeAsync(3000);
    expect(onStop).toHaveBeenCalledWith(result);

    await vi.advanceTimersByTimeAsync(60000);
    expect(checkStatus).toHaveBeenCalledTimes(2);
  });

  it('keeps polling through errors and reports the consecutive count', async () => {
    const { onConsecutiveErrors, onStop, poller } = setup(['error', 'error', 'pending', 'error']);
    poller.start();

    await vi.advanceTimersByTimeAsync(1000 + 2000 + 4000 + 4000);
    expect(onConsecutiveErrors.mock.calls.map(([count]) => count)).toEqual([1, 2, 0, 1]);
    expect(onStop).not.toHaveBeenCalled();
  });

  it('treats a thrown check as an error', async () => {
    const { checkStatus, onConsecutiveErrors, poller } = setup([]);
    checkStatus.mockRejectedValueOnce(new Error('network'));
    poller.start();

    await vi.advanceTimersByTimeAsync(1000);
    expect(onConsecutiveErrors).toHaveBeenCalledWith(1);
    await vi.advanceTimersByTimeAsync(2000);
    expect(checkStatus).toHaveBeenCalledTimes(2);
  });

  it('pauses while hidden without spending the budget and resumes within the initial delay', async () => {
    const { doc, checkStatus, onStop, poller } = setup([]);
    poller.start();
    await vi.advanceTimersByTimeAsync(1000 + 2000 + 4000);
    expect(checkStatus).toHaveBeenCalledTimes(3);

    doc.setHidden(true);
    await vi.advanceTimersByTimeAsync(10 * 60000);
    expect(checkStatus).toHaveBeenCalledTimes(3);
    expect(onStop).not.toHaveBeenCalled();

    doc.setHidden(false);
    await vi.advanceTimersByTimeAsync(1000);
    expect(checkStatus).toHaveBeenCalledTimes(4);
  });

  it('keeps one timer when the page becomes visible repeatedly', async () => {
    const { doc, checkStatus, poller } = setup([]);
    poller.start();
    doc.setHidden(false);
    doc.setHidden(false);
    await vi.advanceTimersByTimeAsync(1000);
    expect(checkStatus).toHaveBeenCalledTimes(1);
  });

  it('reschedules after a check that finishes while hidden', async () => {
    let resolveCheck: (result: PaymentStatusResult) => void = () => {};
    const { doc, checkStatus, poller } = setup([]);
    checkStatus.mockImplementationOnce(() => new Promise((resolve) => (resolveCheck = resolve)));
    poller.start();
    await vi.advanceTimersByTimeAsync(1000);

    doc.setHidden(true);
    resolveCheck('pending');
    await vi.advanceTimersByTimeAsync(60000);
    expect(checkStatus).toHaveBeenCalledTimes(1);

    doc.setHidden(false);
    await vi.advanceTimersByTimeAsync(1000);
    expect(checkStatus).toHaveBeenCalledTimes(2);
  });

  it('does not start while hidden until the page is visible', async () => {
    const { doc, checkStatus, poller } = setup([]);
    doc.hidden = true;
    poller.start();
    await vi.advanceTimersByTimeAsync(60000);
    expect(checkStatus).not.toHaveBeenCalled();

    doc.setHidden(false);
    await vi.advanceTimersByTimeAsync(1000);
    expect(checkStatus).toHaveBeenCalledTimes(1);
  });

  it('restarts with a fresh delay and budget', async () => {
    const { checkStatus, onStop, poller } = setup([]);
    poller.start();
    await vi.advanceTimersByTimeAsync(1000 + 2000 + 4000);
    expect(checkStatus).toHaveBeenCalledTimes(3);

    poller.start();
    await vi.advanceTimersByTimeAsync(1000);
    expect(checkStatus).toHaveBeenCalledTimes(4);
    await vi.advanceTimersByTimeAsync(19000);
    expect(onStop).toHaveBeenCalledWith('timed-out');
  });

  it('can start again after it stopped', async () => {
    const { checkStatus, onStop, poller } = setup(['session-lost']);
    poller.start();
    await vi.advanceTimersByTimeAsync(1000);
    expect(onStop).toHaveBeenCalledWith('session-lost');

    poller.start();
    await vi.advanceTimersByTimeAsync(1000);
    expect(checkStatus).toHaveBeenCalledTimes(2);
  });

  it('removes its visibility listener when it stops', async () => {
    const { doc, poller } = setup([]);
    const remove = vi.spyOn(doc, 'removeEventListener');
    poller.start();
    poller.stop();
    expect(remove).toHaveBeenCalledWith('visibilitychange', expect.any(Function));
  });

  it('stop cancels pending checks without calling onStop', async () => {
    const { doc, checkStatus, onStop, poller } = setup([]);
    poller.start();
    poller.stop();
    doc.setHidden(true);
    doc.setHidden(false);
    await vi.advanceTimersByTimeAsync(60000);
    expect(checkStatus).not.toHaveBeenCalled();
    expect(onStop).not.toHaveBeenCalled();
  });

  it('drops the result of a check that finishes after stop', async () => {
    let resolveCheck: (result: PaymentStatusResult) => void = () => {};
    const { checkStatus, onStop, poller } = setup([]);
    checkStatus.mockImplementationOnce(() => new Promise((resolve) => (resolveCheck = resolve)));
    poller.start();
    await vi.advanceTimersByTimeAsync(1000);

    poller.stop();
    resolveCheck('done');
    await vi.advanceTimersByTimeAsync(60000);
    expect(onStop).not.toHaveBeenCalled();
    expect(checkStatus).toHaveBeenCalledTimes(1);
  });

  it('ignores a check from before a stop and start, and checks again within the initial delay', async () => {
    let resolveCheck: (result: PaymentStatusResult) => void = () => {};
    const { checkStatus, onStop, poller } = setup([]);
    checkStatus.mockImplementationOnce(() => new Promise((resolve) => (resolveCheck = resolve)));
    poller.start();
    await vi.advanceTimersByTimeAsync(1000);

    poller.stop();
    poller.start();
    resolveCheck('session-lost');
    await vi.advanceTimersByTimeAsync(1000);
    expect(onStop).not.toHaveBeenCalled();
    expect(checkStatus).toHaveBeenCalledTimes(2);
  });

  it('counts the visible part of a wait cut short by hiding the page', async () => {
    const { doc, onStop, poller } = setup([], { initialDelayMs: 4000, maxDelayMs: 4000, totalMs: 6000 });
    poller.start();
    await vi.advanceTimersByTimeAsync(3000);
    doc.setHidden(true);
    doc.setHidden(false);
    await vi.advanceTimersByTimeAsync(3000);

    expect(onStop).toHaveBeenCalledWith('timed-out');
  });

  it('resets the consecutive error count on start', async () => {
    const { onConsecutiveErrors, poller } = setup(['error', 'error', 'error']);
    poller.start();
    await vi.advanceTimersByTimeAsync(1000 + 2000);
    expect(onConsecutiveErrors).toHaveBeenLastCalledWith(2);

    poller.start();
    await vi.advanceTimersByTimeAsync(1000);
    expect(onConsecutiveErrors).toHaveBeenLastCalledWith(1);
  });

  it('does not check again while a check is in flight when the page becomes visible', async () => {
    let resolveCheck: (result: PaymentStatusResult) => void = () => {};
    const { doc, checkStatus, poller } = setup([]);
    checkStatus.mockImplementationOnce(() => new Promise((resolve) => (resolveCheck = resolve)));
    poller.start();
    await vi.advanceTimersByTimeAsync(1000);
    doc.setHidden(true);
    doc.setHidden(false);
    await vi.advanceTimersByTimeAsync(5000);
    expect(checkStatus).toHaveBeenCalledTimes(1);

    resolveCheck('pending');
    await vi.advanceTimersByTimeAsync(2000);
    expect(checkStatus).toHaveBeenCalledTimes(2);
  });
});
