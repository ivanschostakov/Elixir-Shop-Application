const assert = require("node:assert/strict")
const test = require("node:test")
const loadTs = require("./load-ts.cjs")

function registration(platform) {
    const state = []
    const calls = []
    let cursor = 0
    const jsx = (type, props) => ({ type, props })
    const { default: RegisterScreen } = loadTs("screens/auth/register-screen.tsx", {
        react: { useState(initial) {
            const index = cursor++
            if (!(index in state)) state[index] = initial
            return [state[index], value => { state[index] = value }]
        } },
        "react/jsx-runtime": { jsx, jsxs: jsx },
        "react-native": {
            Platform: { OS: platform }, Alert: { alert() {} }, ActivityIndicator: "ActivityIndicator",
            Pressable: "Pressable", Text: "Text", TextInput: "TextInput", View: "View",
        },
        "expo-router": { router: {} },
        "@/constants/routes": { ROUTES: {} },
        "@/providers/auth-provider": { useAuth: () => ({ register: async payload => {
            calls.push(payload)
            return { email: payload.email }
        } }) },
        "@/providers/language-provider": { useLanguage: () => ({ t: key => key }) },
        "@/screens/auth/auth-form-layout": { default: "AuthFormLayout" },
        "@/screens/auth/auth-shared.styles": {},
        "@/screens/auth/email-verification-step": { default: "EmailVerificationStep" },
        "@/screens/auth/password-field": { default: "PasswordField" },
        "@/screens/auth/use-auth-form-scroll": { useAuthFormScroll: () => ({
            handleFieldLayout: () => undefined, scrollToField() {},
        }) },
        "@/hooks/use-theme-styles": { useThemeStyles: () => ({}) },
    })
    const render = () => { cursor = 0; return RegisterScreen() }
    function find(tree, predicate) {
        if (!tree || typeof tree !== "object") return []
        if (Array.isArray(tree)) return tree.flatMap(node => find(node, predicate))
        return [...(predicate(tree) ? [tree] : []), ...find(tree.props?.children, predicate)]
    }
    const form = render()
    const fields = find(form, node => node.type === "TextInput" || node.type === "PasswordField")
    for (const [index, value] of ["Anna", "Example", "anna@example.com", "", "password123", "password123"].entries()) {
        fields[index].props.onChangeText(value)
    }
    return {
        calls,
        setPhone: fields[3].props.onChangeText,
        phoneLabel: fields[3].props.accessibilityLabel,
        submit: () => find(render(), node => node.type === "Pressable")[0].props.onPress(),
        error: () => render().props.error,
    }
}

test("Android signup can omit the phone or send one when provided", async () => {
    const optional = registration("android")
    assert.equal(optional.phoneLabel, "auth.register.phoneOptional")
    await optional.submit()
    assert.equal(optional.calls.length, 1)
    assert.equal(Object.hasOwn(optional.calls[0], "phone_number"), false)
    const withPhone = registration("android")
    withPhone.setPhone("+7 (999) 123-45-67")
    await withPhone.submit()
    assert.equal(withPhone.calls[0].phone_number, "+79991234567")
})

test("the updated iOS registration requires a valid phone before sending", async () => {
    const ios = registration("ios")
    await ios.submit()
    assert.equal(ios.error(), "auth.error.phoneRequired")
    ios.setPhone("123")
    await ios.submit()
    assert.equal(ios.error(), "auth.error.invalidPhone")
    assert.equal(ios.calls.length, 0)
    ios.setPhone("+79991234567")
    await ios.submit()
    assert.equal(ios.calls[0].phone_number, "+79991234567")
})
