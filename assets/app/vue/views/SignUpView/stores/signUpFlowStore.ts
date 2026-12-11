import { useSessionStorage } from '@vueuse/core';
import { defineStore } from 'pinia';
import { computed, ref } from 'vue';
import { i18n } from '@/composables/i18n';
import { captureError, captureStep } from '../api';

export const enum SIGN_UP_STEPS {
  INVALID = 0,
  CONFIRM_PLAN = 5,
  USERNAME = 10,
  PASSWORD = 20,
  DONE = 100,
}

export const SIGN_UP_STEPS_TO_STR = {
  [SIGN_UP_STEPS.INVALID]: 'INVALID',
  [SIGN_UP_STEPS.USERNAME]: 'USERNAME',
  [SIGN_UP_STEPS.CONFIRM_PLAN]: 'CONFIRM_PLAN',
  [SIGN_UP_STEPS.PASSWORD]: 'PASSWORD',
  [SIGN_UP_STEPS.DONE]: 'DONE'
}
 
export const useSignUpFlowStore = defineStore('signUpFlow', () => {
  const sessionStorageKeyPrefix = 'accounts/signupFlow'

  // Data
  const name = useSessionStorage(`${sessionStorageKeyPrefix}/name`, null);
  const username = useSessionStorage(`${sessionStorageKeyPrefix}/username`, null);
  const verificationEmail = useSessionStorage(`${sessionStorageKeyPrefix}/verificationEmail`, null);
  const timezone = useSessionStorage(`${sessionStorageKeyPrefix}/timezone`, null);
  // In-memory only!
  const step = ref(SIGN_UP_STEPS.CONFIRM_PLAN);
  const password = ref(null);
  const confirmPassword = ref(null);

  const errorMessage = ref<string | null>(null);

  const fullUsername = computed(() => `${username.value}@${window._page.currentView?.tbProPrimaryDomain}`)

  /**
   * Submits a user sign up request with values from sessionStorage + in-memory password.
   * 
   * If the function fails, errors will probably be filled out.
   * 
   * @returns boolean: true if the user is signed up, or false if it failed in anyway. 
   */
  const submit = async () => {
    if (password.value !== confirmPassword.value) {
      return false;
    }

    const fallback = i18n.t('views.error.fallbackError');
    let response: Response;
    let error;
    try {
      response = await fetch('/api/v1/auth/sign-up/', {
        method: 'POST',
        body: JSON.stringify({
          'email': verificationEmail.value,
          'partialUsername': username.value,
          'name': name.value,
          'password': password.value,
          'zoneinfo': timezone.value,
        }),
        headers: {
          'Content-Type': 'application/json',
          'X-CSRFToken': window._page?.csrfToken,
        },
      });

      if (response.status !== 200) error = await response.json();
    } catch {
      errorMessage.value = fallback;
      captureError(fallback);
      return false;
    }

    if (response.status === 200) {
      $reset(false);
      // Capture the done step.
      // The user will never be in this step but it's a good indicator that they've succeeded.
      captureStep(SIGN_UP_STEPS.DONE);
      return true;
    }

    const type = error?.type;
    if (response.status === 429) {
      errorMessage.value = error?.detail || fallback;
    } else if (type === 'go-to-wait-list') {
      captureError(error.error || fallback);
      errorMessage.value = null;
      window.location.href = error.href;
      return false;
    } else {
      if (typeof type === 'string' && type.startsWith('invalidPassword')) {
        errorMessage.value = i18n.t('views.mail.views.signUp.step2.passwordRequirementsError');
        step.value = SIGN_UP_STEPS.PASSWORD;
      } else {
        errorMessage.value = error?.error || fallback;
        step.value = SIGN_UP_STEPS.USERNAME;
      }
      captureStep(step.value);
    }

    captureError(errorMessage.value);
    return false;
  };

  /**
  * Proceed to the next step of the sign up flow.
  * 
  * Note: There's no previousStep because we intentionally do not have a back button.
  */
  const nextStep = () => {
    let nextStepValue = SIGN_UP_STEPS.INVALID;
    switch (step.value) {
      case SIGN_UP_STEPS.CONFIRM_PLAN:
        nextStepValue = SIGN_UP_STEPS.USERNAME;
        break;
      case SIGN_UP_STEPS.USERNAME:
        nextStepValue = SIGN_UP_STEPS.PASSWORD;
        break;
      case SIGN_UP_STEPS.PASSWORD:
        nextStepValue = SIGN_UP_STEPS.DONE;
        return;
    }
    captureStep(nextStepValue);
    step.value = nextStepValue;
  }

  /**
   * Restore default state
   * By default we also reset the current step, but this behaviour can be disabled with the resetStep param.
   */
  const $reset = (resetStep: boolean = true) => {
    name.value = null;
    username.value = null;
    verificationEmail.value = null;
    password.value = null;
    confirmPassword.value = null;
    timezone.value = null;
    errorMessage.value = null;
    if (resetStep) {
      step.value = SIGN_UP_STEPS.USERNAME;
    }
  };

  return {
    name, username, password, confirmPassword, timezone, errorMessage, step, nextStep, fullUsername, verificationEmail, submit, $reset,
  };
});
