import { useEffect, useRef, useState } from 'react';

export interface DeleteRequest {
  title: string;
  description: string;
  remove: () => Promise<void>;
}

export function DeleteDialog({ request, onClose }: {
  request: DeleteRequest;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const element = dialog.current!;
    element.showModal();
    return () => element.close();
  }, []);

  async function confirm() {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      await request.remove();
      onClose();
    } catch (err) {
      setBusy(false);
      setError(err instanceof Error ? err.message : 'Could not delete. Please try again.');
    }
  }

  return (
    <dialog
      ref={dialog}
      aria-labelledby="delete-title"
      aria-describedby="delete-description"
      onCancel={(event) => {
        event.preventDefault();
        if (!busy) onClose();
      }}
      className="m-auto w-[min(92vw,25rem)] rounded-2xl bg-white p-6 text-[#141518] shadow-xl backdrop:bg-black/50 dark:bg-[#1C1C1E] dark:text-white"
    >
      <h2 className="text-lg font-semibold" id="delete-title">{request.title}</h2>
      <p id="delete-description" className="mt-2 text-sm leading-relaxed break-words">
        {request.description} This cannot be undone.
      </p>
      {error && <p className="mt-3 text-sm text-red-600 dark:text-red-300" role="alert">{error}</p>}
      <div className="mt-6 flex justify-end gap-3 text-sm font-medium">
        <button type="button" disabled={busy} onClick={onClose} className="rounded-xl px-4 py-2">
          Cancel
        </button>
        <button type="button" disabled={busy} onClick={confirm}
          className="rounded-xl bg-red-700 px-4 py-2 text-white disabled:opacity-60">
          {busy ? 'Deleting…' : 'Delete'}
        </button>
      </div>
    </dialog>
  );
}
