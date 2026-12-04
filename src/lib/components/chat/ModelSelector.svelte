<script lang="ts">
	import { pinnedModels, settings, user } from '$lib/stores';
	import { getContext, onMount } from 'svelte';
	import { toast } from 'svelte-sonner';
	import Selector from './ModelSelector/Selector.svelte';
	import Tooltip from '../common/Tooltip.svelte';

	import { updateUserSettings } from '$lib/apis/users';
	import { resolveLocalizedModelName } from '$lib/utils/localizedContent';
	import equal from 'fast-deep-equal';
	import { getChatContext } from '$lib/components/chat/context';
	const { models } = getChatContext();

	const i18n = getContext('i18n');

	let mounted = false;
	onMount(() => { setTimeout(() => { mounted = true; }, 3000); });

	export let selectedModels = [''];
	export let disabled = false;

	export let showSetDefault = true;
	export let multipleEnabled = true;
	export let onModelSelect: (models: string[]) => void = () => {};
	export let className = undefined;
	export let triggerClassName = 'text-lg';
	export let placement: 'top' | 'bottom' | 'auto' = 'bottom';
	export let align: 'start' | 'end' = 'start';

	let selector;
	let compareModels = false;
	$: selectedModelIdx = selectedModels.length <= 1 ? 0 : selectedModels.length - 1;

	const saveDefaultModel = async () => {
		const hasEmptyModel = selectedModels.filter((it) => it === '');
		if (hasEmptyModel.length) {
			toast.error($i18n.t('Choose a model before saving...'));
			return;
		}
		settings.set({ ...$settings, models: selectedModels });
		await updateUserSettings(localStorage.token, { ui: $settings });

		toast.success($i18n.t('Default model updated'));
		showSetDefault = false;
	};

	const pinModelHandler = async (modelId) => {
		let pinnedModels = $settings?.pinnedModels ?? [];

		if (pinnedModels.includes(modelId)) {
			pinnedModels = pinnedModels.filter((id) => id !== modelId);
		} else {
			pinnedModels = [...new Set([...pinnedModels, modelId])];
		}

		settings.set({ ...$settings, pinnedModels: pinnedModels });
		await updateUserSettings(localStorage.token, { ui: $settings });
	};

	const autoSaveDefaultModel = async () => {
		const hasEmptyModel = selectedModels.filter((it) => it === '');
		if (hasEmptyModel.length) return;
		const updatedSettings = { ...$settings, models: selectedModels };
		settings.set(updatedSettings);
		localStorage.setItem('settings', JSON.stringify(updatedSettings));
		document.cookie = `garnet_default_model=${selectedModels[0]};path=/;max-age=31536000`;
		sessionStorage.removeItem('selectedModels');
		await updateUserSettings(localStorage.token, { ui: updatedSettings });
	};

	$: if (selectedModels.length > 0 && ($models ?? []).length > 0) {
		const _selectedModels = selectedModels.map((model) =>
			model.startsWith('agent:') || ($models ?? []).map((m) => m.id).includes(model) ? model : ''
		);

		if (JSON.stringify(_selectedModels) !== JSON.stringify(selectedModels)) {
			if (!_selectedModels.every((m) => m === '')) {
				selectedModels = _selectedModels;
			}
		}
	}

	$: canCompare =
		multipleEnabled &&
		($user?.role === 'admin' || ($user?.permissions?.chat?.multiple_models ?? true));

	$: if (!canCompare && (compareModels || selectedModels.length > 1)) {
		compareModels = false;

		if (selectedModels.length > 1) {
			selectedModels = [selectedModels[0]];
			onModelSelect(selectedModels);
		}
	}

	$: if (canCompare && selectedModels.length > 1 && !compareModels) {
		compareModels = true;
	}
</script>

<div class="flex min-w-0 max-w-full flex-col items-start">
	<div class="flex min-w-0 max-w-full">
		<div class="min-w-0 max-w-full overflow-hidden">
			<div class="min-w-0 max-w-full">
				<Selector
					bind:this={selector}
					id="model"
					placeholder={$i18n.t('Select a model')}
					items={($models ?? []).map((model) => ({
						value: model.id,
						label: resolveLocalizedModelName(model, $i18n.language),
						model: model
					}))}
					{pinModelHandler}
					{className}
					{triggerClassName}
					{placement}
					{align}
					{showSetDefault}
					onSetDefault={saveDefaultModel}
					multipleEnabled={canCompare}
					{disabled}
					bind:compareEnabled={compareModels}
					bind:values={selectedModels}
					{onModelSelect}
				/>
			</div>

			{#if $user?.role === 'admin' || ($user?.permissions?.chat?.multiple_models ?? true)}
				{#if selectedModelIdx === 0}
					<div
						class="  self-center mx-1 disabled:text-gray-600 disabled:hover:text-gray-600 -translate-y-[0.5px]"
					>
						<Tooltip content={$i18n.t('Add Model')}>
							<button
								class=" "
								{disabled}
								on:click={() => {
									selectedModels = [...selectedModels, ''];
								}}
								aria-label="Add Model"
							>
								<svg
									xmlns="http://www.w3.org/2000/svg"
									fill="none"
									viewBox="0 0 24 24"
									stroke-width="2"
									stroke="currentColor"
									class="size-3.5"
								>
									<path stroke-linecap="round" stroke-linejoin="round" d="M12 6v12m6-6H6" />
								</svg>
							</button>
						</Tooltip>
					</div>
				{:else}
					<div
						class="  self-center mx-1 disabled:text-gray-600 disabled:hover:text-gray-600 -translate-y-[0.5px]"
					>
						<Tooltip content={$i18n.t('Remove Model')}>
							<button
								{disabled}
								on:click={() => {
									selectedModels.splice(selectedModelIdx, 1);
									selectedModels = selectedModels;
								}}
								aria-label="Remove Model"
							>
								<svg
									xmlns="http://www.w3.org/2000/svg"
									fill="none"
									viewBox="0 0 24 24"
									stroke-width="2"
									stroke="currentColor"
									class="size-3"
								>
									<path stroke-linecap="round" stroke-linejoin="round" d="M19.5 12h-15" />
								</svg>
							</button>
						</Tooltip>
					</div>
				{/if}
			{/if}
		</div>
	</div>
</div>
