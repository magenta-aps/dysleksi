import { Modal } from "bootstrap";

export class Form {
    constructor(domElem) {
        this.domElem = domElem;
        this.domElem.addEventListener("submit", () => this.disableSubmit());

        this.testPersonChoice = this.element(".test-person");
        this.testPersonContents = this.element(".test-person-contents");
        this.testPersonConsentRequired = this.element("#consent-required");
        this.handleTestPersonChoice();

        this.testChoice = this.element(".test");
        this.testContents = this.element(".test-contents");
        this.handleTestChoice();

        this.submitButton = this.element("button[type=submit]");
        this.consentRequiredModal = Modal.getOrCreateInstance(
            "#consent-required-modal",
        );
        this.handleSubmitButton();

        this.modalSubmitButton = document.querySelector(
            "#consent-required-modal .confirm-btn",
        );
        this.handleModalSubmitButton();

        this.state = {
            consentRequired: false,
        };
    }

    handleTestPersonChoice() {
        const select = this.testPersonChoice.querySelector("select");
        select.addEventListener("select", (evt) =>
            this.updateTestPersonContents(evt.detail),
        );
    }

    handleTestChoice() {
        const select = this.testChoice.querySelector("select");
        select.addEventListener("change", () =>
            this.updateTestContents(this.testChoice),
        );
        this.updateTestContents(this.testChoice);
    }

    handleSubmitButton() {
        this.submitButton.addEventListener("click", (evt) => {
            if (this.state.consentRequired) {
                this.consentRequiredModal.show();
                evt.preventDefault();
            }
        });
    }

    handleModalSubmitButton() {
        this.modalSubmitButton.addEventListener("click", () => {
            this.domElem.submit();
        });
    }

    updateTestPersonContents(data) {
        const addItem = (name, value) => {
            const dt = document.createElement("dt");
            dt.textContent = name;
            const dd = document.createElement("dd");
            dd.textContent = value;
            this.testPersonContents.append(dt);
            this.testPersonContents.append(dd);
        };

        const addParents = (name, parents) => {
            const dt = document.createElement("dt");
            dt.textContent = name;
            const dd = document.createElement("dd");
            for (parent of parents) {
                const p = document.createElement("p");
                p.textContent = parent.first_name + " " + parent.last_name;
                dd.append(p);
            }
            this.testPersonContents.append(dt);
            this.testPersonContents.append(dd);
        };

        this.testPersonContents.innerHTML = "";
        addItem(gettext("Navn:"), data.text);
        addItem(gettext("Fødseldato:"), data.dob || "-");
        addItem(gettext("Klasse:"), data.class || "-");
        addItem(gettext("Skole:"), data.institution || "-");
        addItem(gettext("Kommune:"), data.municipality || "-");
        addParents(gettext("Forældre/værger:"), data.parents);

        this.display(
            this.testPersonContents,
            this.testPersonContents.children.length > 0,
        );
        this.display(this.testPersonConsentRequired, data.consent_required);

        this.state.consentRequired = data.consent_required;
    }

    updateTestContents(choice) {
        const select = choice.querySelector("select");
        const parts = select.options[select.selectedIndex].dataset.parts ?? "[]";
        this.testContents.replaceChildren(
            ...JSON.parse(parts).map((name) => {
                const item = document.createElement("li");
                item.textContent = name;
                return item;
            }),
        );
        this.display(this.testContents, this.testContents.children.length > 0);
    }

    disableSubmit() {
        this.submitButton.disabled = true;
        this.submitButton.querySelector("i").className =
            "spinner-border spinner-border-sm";
    }

    element(selector) {
        const elem = this.domElem.querySelector(selector);
        return elem;
    }

    display(element, state) {
        element.classList.toggle("d-none", !state);
    }
}

export function initForm() {
    new Form(document.querySelector("form.start-room"));
}

document.addEventListener("DOMContentLoaded", initForm);
