import type { PhoneView } from './connection';

// The baseline is private to a socket. Older history pages and optimistic
// changes made outside that socket must not shift an incoming prefix.
export function phoneFrames() {
  let prior: PhoneView | undefined;
  let sequence = 0;
  return (frame: { type: string; sequence?: number; keep?: number; view: PhoneView }) => {
    if (frame.type === 'alive') return;
    const { view, keep } = frame;
    if (!Array.isArray(view?.messages)) throw Error('invalid view');
    if (frame.type === 'delta') {
      if (
        !prior ||
        frame.sequence !== sequence + 1 ||
        !Number.isInteger(keep) ||
        !keep ||
        keep < 1 ||
        keep > prior.messages.length ||
        prior.session !== view.session ||
        prior.workspace !== view.workspace ||
        prior.device !== view.device ||
        prior.access !== view.access ||
        prior.focus !== view.focus ||
        prior.channel !== view.channel ||
        prior.locked !== view.locked ||
        JSON.stringify(prior.options) !== JSON.stringify(view.options)
      )
        throw Error('missing or mismatched phone view');
      prior = { ...view, messages: [...prior.messages.slice(0, keep), ...view.messages] };
    } else if (frame.type === 'view') prior = view;
    else throw Error('unexpected phone frame');
    sequence = frame.sequence || 0;
    return prior;
  };
}
