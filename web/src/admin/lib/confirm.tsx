import { createContext, useCallback, useContext, useRef, useState, type ReactNode } from "react";
import { TriangleAlert } from "lucide-react";
import { Modal } from "../components/Modal";

export interface ConfirmOptions {
  title: string;
  message?: ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  danger?: boolean;
}

type ConfirmFn = (options: ConfirmOptions) => Promise<boolean>;

const ConfirmContext = createContext<ConfirmFn | null>(null);

export function ConfirmProvider({ children }: { children: ReactNode }) {
  const [options, setOptions] = useState<ConfirmOptions | null>(null);
  const resolver = useRef<((value: boolean) => void) | null>(null);
  const confirmButton = useRef<HTMLButtonElement>(null);
  const cancelButton = useRef<HTMLButtonElement>(null);

  const confirm = useCallback<ConfirmFn>((opts) => {
    resolver.current?.(false);
    setOptions(opts);
    return new Promise<boolean>((resolve) => {
      resolver.current = resolve;
    });
  }, []);

  const close = (value: boolean) => {
    resolver.current?.(value);
    resolver.current = null;
    setOptions(null);
  };

  return (
    <ConfirmContext.Provider value={confirm}>
      {children}
      <Modal
        open={options !== null}
        title={options?.title ?? ""}
        onClose={() => close(false)}
        size="sm"
        initialFocus={options?.danger ? cancelButton : confirmButton}
        footer={
          <>
            <button ref={cancelButton} className="btn" onClick={() => close(false)}>
              {options?.cancelLabel ?? "Cancel"}
            </button>
            <button
              ref={confirmButton}
              className={options?.danger ? "btn btn-danger-solid" : "btn btn-primary"}
              onClick={() => close(true)}
            >
              {options?.confirmLabel ?? "Confirm"}
            </button>
          </>
        }
      >
        <div className="confirm-body">
          {options?.danger && (
            <span className="confirm-icon" aria-hidden>
              <TriangleAlert size={20} />
            </span>
          )}
          <div className="confirm-message">{options?.message}</div>
        </div>
      </Modal>
    </ConfirmContext.Provider>
  );
}

export function useConfirm(): ConfirmFn {
  const ctx = useContext(ConfirmContext);
  if (!ctx) throw new Error("useConfirm outside ConfirmProvider");
  return ctx;
}
