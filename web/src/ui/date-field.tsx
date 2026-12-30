"use client";
import type { ComponentPropsWithoutRef, ReactNode, Ref } from "react";
import { useDateEcho } from "./date-echo";

export function DateField({
    id,
    label,
    value,
    describedBy,
    invalid,
    children,
    ...input
}: Omit<
    ComponentPropsWithoutRef<"input">,
    "id" | "type" | "value" | "aria-describedby" | "aria-invalid" | "children"
> & {
    id: string;
    label: string;
    value: string;
    describedBy?: string;
    invalid?: boolean;
    children?: ReactNode;
    ref?: Ref<HTMLInputElement>;
}) {
    const echo = useDateEcho(value);
    const echoId = `${id}-date`;
    return (
        <div className="field">
            <label htmlFor={id}>{label}</label>
            <input
                {...input}
                id={id}
                type="date"
                value={value}
                aria-invalid={invalid || undefined}
                aria-describedby={
                    echo
                        ? describedBy
                            ? `${echoId} ${describedBy}`
                            : echoId
                        : describedBy
                }
            />
            {echo && (
                <span className="field-hint field-date-echo" id={echoId}>
                    {echo}
                </span>
            )}
            {children}
        </div>
    );
}
