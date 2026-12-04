/**
 * @vitest-environment jsdom
 */
import { vi, describe, it, expect, beforeEach } from "vitest";
import { Form, initForm } from "../../admin/start-dyslexia-test-form.js";

const mockDoc = `
    <form class="start-room">
        <div class="test-person">
            <select name="test_person" class="form-select" id="id_test_person">
                <option value="" selected>- Vælg en valgmulighed -</option>
                <option value="1">Person Personsen (1)</option>
            </select>
            <ul class="test-person-contents d-none"></ul>
            <div id="consent-required" class="d-none"></div>
        </div>
        <div class="test">
            <select name="test" class="form-select" id="id_test">
                <option value="" selected>- Vælg en valgmulighed -</option>
                <option value="1" data-parts='["Bogstavlyde", "Forlyd"]'>Midt 1. klasse (dummy)</option>
            </select>
            <ul class="test-contents d-none"></ul>
        </div>
        <button type="submit"><i class="ph ph-check"></i></button>
    </form>
    <div id="consent-required-modal" class="modal fade">
        <div class="modal-dialog modal-lg">
            <div class="modal-content">
                <div class="modal-footer">
                    <button class="confirm-btn">Indhent samtykke</button>
                </div>
            </div>
        </div>
    </div>
`;

describe("Form", () => {
    const getInstance = () => {
        return new Form(document.querySelector("form.start-room"));
    };

    beforeEach(() => {
        document.body.innerHTML = mockDoc;
        vi.stubGlobal("gettext", (s) => {
            return s;
        });
    });

    it("initializes", () => {
        const form = getInstance();
        expect(form.domElem).not.toBeNull();
        expect(form.testPersonChoice).not.toBeNull();
        expect(form.testPersonContents).not.toBeNull();
        expect(form.testPersonConsentRequired).not.toBeNull();
        expect(form.testChoice).not.toBeNull();
        expect(form.testContents).not.toBeNull();
    });

    it("shows the contents of the selected test person", () => {
        const form = getInstance();
        const select = form.testPersonChoice.querySelector("select");
        const list = form.testPersonContents;
        const div = form.testPersonConsentRequired;
        expect(list.classList).toContain("d-none");
        expect(div.classList).toContain("d-none");

        const data = {
            id: "1",
            text: "Text (1)",
            parents: [
                {
                    cpr: "0101012222",
                    first_name: "Fornavn",
                    last_name: "Efternavn",
                },
            ],
            consent_required: true,
        };
        select.value = "1";
        select.dispatchEvent(new CustomEvent("select", { detail: data }));
        expect(list.classList).not.toContain("d-none");
        expect(div.classList).not.toContain("d-none");
    });

    it("shows the contents of the selected test", () => {
        const form = getInstance();
        const select = form.testChoice.querySelector("select");
        const list = form.testChoice.querySelector(".test-contents");
        expect(list.classList).toContain("d-none");

        select.value = "1";
        select.dispatchEvent(new Event("change"));
        expect(list.classList).not.toContain("d-none");
        expect([...list.children].map((li) => li.textContent)).toStrictEqual([
            "Bogstavlyde",
            "Forlyd",
        ]);

        select.value = "";
        select.dispatchEvent(new Event("change"));
        expect(list.classList).toContain("d-none");
        expect(list.children.length).toBe(0);
    });

    it("disables the submit button and shows a spinner on submit", () => {
        const form = getInstance();
        const button = form.domElem.querySelector("button[type=submit]");
        form.domElem.dispatchEvent(new Event("submit"));
        expect(button.disabled).toBe(true);
        expect(button.querySelector("i").className).toBe(
            "spinner-border spinner-border-sm",
        );
    });

    it("displays a 'consent required' modal if selected test person is under 18", () => {
        const form = getInstance();
        const button = form.domElem.querySelector("button[type=submit]");
        form.state.consentRequired = true;
        button.dispatchEvent(new Event("click"));
        expect(form.consentRequiredModal._isShown).toBeTruthy();
    });

    it("does not display a 'consent required' modal if selected test person is over 18", () => {
        const form = getInstance();
        const button = form.domElem.querySelector("button[type=submit]");
        form.state.consentRequired = false;
        button.dispatchEvent(new Event("click"));
        expect(form.consentRequiredModal._isShown).toBeFalsy();
    });

    it("submits the form if the consent requirement is confirmed", () => {
        const form = getInstance();
        const spySubmit = vi.spyOn(form.domElem, "submit");
        form.modalSubmitButton.dispatchEvent(new Event("click"));
        expect(spySubmit).toHaveBeenCalled();
    });
});

describe("initForm", () => {
    beforeEach(() => {
        document.body.innerHTML = mockDoc;
    });

    it("finds the 'start-room' form in document", () => {
        const form = initForm();
        expect(form).not.toBeNull();
    });
});
