'use client';

import * as React from 'react';
import { Tooltip as TooltipPrimitive } from 'radix-ui';

import { cn } from '@/lib/utils';

const HasTooltipProvider = React.createContext(false);

function TooltipProvider({
	delayDuration = 0,
	...props
}: React.ComponentProps<typeof TooltipPrimitive.Provider>) {
	return (
		<HasTooltipProvider.Provider value={true}>
			<TooltipPrimitive.Provider
				data-slot="tooltip-provider"
				delayDuration={delayDuration}
				{...props}
			/>
		</HasTooltipProvider.Provider>
	);
}

function Tooltip({ ...props }: React.ComponentProps<typeof TooltipPrimitive.Root>) {
	const provided = React.useContext(HasTooltipProvider);
	const root = <TooltipPrimitive.Root data-slot="tooltip" {...props} />;
	return provided ? root : <TooltipProvider>{root}</TooltipProvider>;
}

function TooltipTrigger({ ...props }: React.ComponentProps<typeof TooltipPrimitive.Trigger>) {
	return <TooltipPrimitive.Trigger data-slot="tooltip-trigger" {...props} />;
}

function TooltipContent({
	className,
	sideOffset = 0,
	children,
	...props
}: React.ComponentProps<typeof TooltipPrimitive.Content>) {
	return (
		<TooltipPrimitive.Portal>
			<TooltipPrimitive.Content
				data-slot="tooltip-content"
				sideOffset={sideOffset}
				className={cn(
					'z-50 inline-flex w-fit max-w-xs origin-(--radix-tooltip-content-transform-origin) items-center gap-(--control-gap-md) rounded-md bg-foreground px-(--tooltip-padding-inline) py-(--tooltip-padding-block) text-xs text-background duration-(--motion-duration-fast) ease-(--motion-ease-standard) has-data-[slot=kbd]:pr-1.5 data-[side=bottom]:slide-in-from-top-2 data-[side=left]:slide-in-from-right-2 data-[side=right]:slide-in-from-left-2 data-[side=top]:slide-in-from-bottom-2 **:data-[slot=kbd]:relative **:data-[slot=kbd]:isolate **:data-[slot=kbd]:z-50 **:data-[slot=kbd]:rounded-sm data-[state=delayed-open]:animate-in data-[state=delayed-open]:fade-in-0 data-[state=delayed-open]:zoom-in-95 data-open:animate-in data-open:fade-in-0 data-open:zoom-in-95 data-closed:animate-out data-closed:fade-out-0 data-closed:zoom-out-95',
					className,
				)}
				{...props}
			>
				{children}
				<TooltipPrimitive.Arrow className="z-50 size-2.5 translate-y-[calc(-50%-2px)] rotate-45 rounded-sm bg-foreground fill-foreground" />
			</TooltipPrimitive.Content>
		</TooltipPrimitive.Portal>
	);
}

// Measure on demand so a resized panel uses its current line clamp and width.
function TruncatedText({ children, fullText = children, ...props }: Omit<React.ComponentPropsWithoutRef<'span'>, 'title' | 'children'> & {
	children: string;
	fullText?: string;
}) {
	const label = React.useRef<HTMLSpanElement>(null);
	const [open, setOpen] = React.useState(false);
	function handleOpenChange(next: boolean) {
		const el = label.current;
		setOpen(next && !!el && (fullText !== children ||
			el.scrollWidth > el.clientWidth || el.scrollHeight > el.clientHeight));
	}
	return (
		<Tooltip open={open} onOpenChange={handleOpenChange}>
			<TooltipTrigger asChild>
				<span ref={label} {...props}>{children}</span>
			</TooltipTrigger>
			<TooltipContent className="wrap-anywhere">{fullText}</TooltipContent>
		</Tooltip>
	);
}

export { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger, TruncatedText };
