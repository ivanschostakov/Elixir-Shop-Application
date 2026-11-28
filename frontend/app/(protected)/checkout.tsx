import PaymentScreen from "@/screens/payment/payment-screen"
import CheckoutScreen from "@/screens/checkout/checkout-screen"

export default function CheckoutRoute() {
    return <PaymentScreen CheckoutForm={CheckoutScreen} />
}
