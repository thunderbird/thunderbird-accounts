// @vitest-environment happy-dom
import { flushPromises, mount } from '@vue/test-utils';
import { afterEach, expect, it, vi } from 'vitest';
import i18n from '@/composables/i18n';
import ContactSupportForm from './ContactSupportForm.vue';

afterEach(() => {
  vi.restoreAllMocks();
  document.body.replaceChildren();
});

it('keeps fields with the same translated label separate and displays localized submission errors', async () => {
  window._page = { recoveryEmail: 'test@example.org', serverMessages: [] };
  const fields = [
    { id: 1, title: 'Objet', type: 'subject', required: true },
    { id: 2, title: 'Objet', type: 'text', required: false },
  ];
  const fetch = vi.spyOn(globalThis, 'fetch')
    .mockResolvedValueOnce(Response.json({ success: true, ticket_fields: fields }))
    .mockResolvedValueOnce(Response.json({ has_account: true, is_on_allow_list: true }))
    .mockResolvedValueOnce(Response.json({ success: false, error: 'Description obligatoire' }, { status: 400 }))
    .mockRejectedValueOnce(new TypeError('Failed to fetch'));
  const wrapper = mount(ContactSupportForm, { attachTo: document.body, global: { plugins: [i18n] } });
  await flushPromises();

  await wrapper.get('[name="field-1"]').setValue('Subject text');
  await wrapper.get('[name="field-2"]').setValue('Other text');
  await wrapper.get('form').trigger('submit');
  await vi.waitFor(() => expect(wrapper.text()).toContain('Description obligatoire'));

  const body = fetch.mock.calls[2][1].body as FormData;
  expect(JSON.parse(body.get('data') as string).fields).toEqual([
    { ...fields[0], value: 'Subject text' },
    { ...fields[1], value: 'Other text' },
  ]);

  await wrapper.get('form').trigger('submit');
  await vi.waitFor(() => expect(wrapper.text()).toContain(i18n.global.t('views.contact.errorSubmittingForm')));
  expect(wrapper.text()).not.toContain('Failed to fetch');
  wrapper.unmount();
});
