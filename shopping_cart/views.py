from django.contrib import messages
from django.conf import settings
from django.db import transaction
from django.shortcuts import render, redirect, reverse, \
    get_object_or_404
from django.views.decorators.http import require_POST
from lessons.models import Product
from schools.models import ScoLessons, ScoSchool
from users.models import Swimling
from .cart import Cart
from .forms import CartAddProductForm, NewSwimlingForm, DirectOrderForm
from django.contrib.auth.decorators import login_required
from decimal import Decimal
from django.http import Http404
from django.urls import reverse
from lessons_orders.models import Order as LessonOrder, OrderItem as LessonOrderItem
from schools_orders.models import Order as SchoolOrder, OrderItem as SchoolOrderItem
from lessons_bookings.models import Term
from utils.terms_utils import get_term_context_data, acting_as_staff, booking_pause_notice, public_booking_paused
from schools_bookings.models import ScoTerm
from utils.terms_utils import get_current_term, get_current_sco_term, get_next_term
from boipa.views import initiate_boipa_payment_session
from lessons_bookings.utils.enrollment import handle_lessons_enrollment
from django.http import HttpResponse
from coupons.forms import CouponApplyForm
from coupons.models import Coupon
from coupons.services import CouponService, compute_cart_totals, MAX_COUPONS_PER_ORDER
from django.core.exceptions import ValidationError
import logging
from datetime import timedelta
from django.utils import timezone


COUPON_CODES_SESSION_KEY = 'coupon_codes'


def _get_applied_coupon_codes(session):
    """Read applied coupon codes from session, migrating legacy single-coupon key."""
    codes = list(session.get(COUPON_CODES_SESSION_KEY, []))
    legacy = session.get('coupon_code')
    if legacy and legacy not in codes:
        codes.append(legacy)
    return codes


def _clear_applied_coupons(session):
    for key in (COUPON_CODES_SESSION_KEY, 'coupon_code', 'coupon_discount'):
        session.pop(key, None)


def _set_applied_coupon_codes(session, codes):
    session[COUPON_CODES_SESSION_KEY] = codes
    # Drop the legacy single-coupon keys so they don't conflict with the list
    session.pop('coupon_code', None)
    session.pop('coupon_discount', None)


def _coupon_context(request):
    """The coupon usage_context for whatever is currently in the cart.

    Coupons can be scoped to 'lessons' or 'schools'. The cart is shared between
    both, so this must be derived rather than assumed: the cart used to validate
    everything as 'lessons' while checkout validated school carts as 'schools',
    which meant a lessons-scoped coupon showed a discount in the cart and then
    failed silently at checkout, charging the customer the undiscounted amount.
    """
    cart_type = request.session.get(f"{settings.CART_SESSION_ID}_type", None)
    return 'schools' if cart_type == 'school' else 'lessons'


def _cart_subtotal(cart):
    total = Decimal('0.00')
    for item_data in cart.cart.values():
        total += Decimal(item_data['price']) * item_data['quantity']
    return total


def _ensure_rebooking_open(request):
    """Redirect to the dashboard with an error if rebooking is closed."""
    term_data = get_term_context_data()
    current_phase = term_data.get('current_phase_id')

    if current_phase == 'RB':
        return None

    # 'PA' is the tail of the same rebooking window, cut short so classes can be
    # finalised. Staff keep rebooking through it on a guardian's behalf; the
    # public does not.
    if current_phase == 'PA':
        if acting_as_staff(request):
            return None
        messages.error(request, booking_pause_notice(term_data.get('current_term')))
        return redirect('swimling_dashboard:guardian_dashboard')

    messages.error(request, "Rebooking is not currently available.")
    return redirect('swimling_dashboard:guardian_dashboard')


# Create a logger object
logger = logging.getLogger('cart')


@login_required
@require_POST
def cart_add(request, product_id, type):  # type could be 'lesson' or 'school'
    cart = Cart(request)
    if type == 'lesson':
        product = get_object_or_404(Product, id=product_id)
    elif type == 'school':
        product = get_object_or_404(ScoLessons, id=product_id)
    else:
        raise Http404("Product type is not defined")

    # The pause closes public lesson booking outright between a term's pause_date
    # and its booking_date. Staff (including staff hijacking a guardian) still
    # book swimlings in, and school bookings are not affected.
    if type == 'lesson' and public_booking_paused(request):
        messages.error(request, booking_pause_notice())
        return redirect('swimling_dashboard:guardian_dashboard')

    form = CartAddProductForm(user=request.user, data=request.POST)
    if form.is_valid():
        swimling = form.cleaned_data['swimling']
        swimling_id = swimling.id

        # Determine the appropriate term for pricing
        term = None
        if type == 'lesson':
            from utils.terms_utils import get_term_context_data
            from lessons_bookings.models import LessonEnrollment
            term_data = get_term_context_data()
            phase = term_data.get('current_phase_id')
            current_term = term_data.get('current_term')
            next_term = term_data.get('next_term')

            # BK phase: Always book into current term
            if phase == 'BK':
                term = current_term
            # BN phase: Always book into next term
            elif phase == 'BN':
                term = next_term
            # RB (and the PA pause that ends it): Check if swimling is currently enrolled
            elif phase in ('RB', 'PA'):
                # Check if swimling has enrollment in current term
                is_enrolled = LessonEnrollment.objects.filter(
                    swimling_id=swimling_id,
                    term=current_term
                ).exists()
                # If enrolled, book into next term (rebooking), otherwise current term (new booking)
                term = next_term if is_enrolled else current_term
            else:
                # Fallback to current term
                term = current_term

        if type == 'lesson':
            from lessons_bookings.utils.enrollment import already_enrolled
            if already_enrolled(swimling, product, term):
                messages.error(request, f"{swimling} is already booked into {product} for this term.")
                return redirect('shopping_cart:cart_detail')

        # Call the add method with the correct parameters including type and term
        cart.add(product=product, type=type, swimling_id=swimling_id, term=term)

        messages.success(request, "Item successfully added to cart.")
        return redirect('shopping_cart:cart_detail')
    else:
        messages.error(request, "There was an error with your form submission.")
        return redirect('some_error_handling_view')


@login_required
@require_POST
def cart_remove(request, product_id, type, swimling_id):
    cart = Cart(request)
    cart_key = f"{type}_{product_id}_{swimling_id}"
    try:
        cart.remove(cart_key)
        messages.success(request, "Item removed from cart.")
    except KeyError:
        messages.error(request, "Item not found in cart.")
    return redirect('shopping_cart:cart_detail')


def cart_detail(request):
    cart = Cart(request)
    cart_items = []
    total_price = Decimal('0.00')

    for item_key, item_data in cart.cart.items():
        product_type, product_id, swimling_id = item_key.split('_')

        if product_type == 'lesson':
            product = Product.objects.filter(id=product_id).first()
        elif product_type == 'school':
            product = ScoLessons.objects.filter(id=product_id).first()
        else:
            continue  # skip unknown types

        swimling = Swimling.objects.filter(id=swimling_id).first()
        if not product or not swimling:
            continue

        item_total = Decimal(item_data['price']) * item_data['quantity']
        total_price += item_total

        cart_items.append({
            'product_id': product_id,
            'product': product,
            'price': item_data['price'],
            'swimling': swimling,
            'total_price': item_total,
            'type': product_type,
        })

    # Include the coupon form
    coupon_form = CouponApplyForm()

    # Recompute totals from the currently applied coupon codes
    user = request.user if request.user.is_authenticated else None
    codes = _get_applied_coupon_codes(request.session)
    totals = compute_cart_totals(
        user=user, subtotal=total_price, codes=codes, context=_coupon_context(request)
    )

    # Drop any codes that no longer validate so the session stays clean
    valid_codes = [a['code'] for a in totals['applied']]
    if valid_codes != codes:
        _set_applied_coupon_codes(request.session, valid_codes)

    return render(request, 'shopping_cart/detail.html', {
        'cart_items': cart_items,
        'total_price': total_price,
        'coupon_form': coupon_form,
        'applied_coupons': totals['applied'],
        'total_discount': totals['total_discount'],
        'final_price': totals['final_price'],
        'max_coupons': MAX_COUPONS_PER_ORDER,
    })


@login_required
@require_POST
def validate_coupon(request):
    """HTMX endpoint to add a coupon to the applied list and return the refreshed panel."""
    cart = Cart(request)
    new_code = request.POST.get("code", "").strip()
    subtotal = _cart_subtotal(cart)
    existing_codes = _get_applied_coupon_codes(request.session)
    error_message = None

    if not new_code:
        error_message = "Please enter a coupon code"
    elif new_code in existing_codes:
        error_message = "That coupon is already applied"
    elif len(existing_codes) >= MAX_COUPONS_PER_ORDER:
        error_message = f"You can apply at most {MAX_COUPONS_PER_ORDER} coupons per order"
    else:
        try:
            new_coupon = Coupon.objects.get(code=new_code)
        except Coupon.DoesNotExist:
            new_coupon = None
            error_message = "Invalid coupon code"

        if new_coupon is not None:
            # Stacking rule: only fixed-amount coupons may stack
            if existing_codes:
                if new_coupon.discount_type != 'fixed':
                    error_message = "Only fixed-amount coupons can be combined"
                else:
                    existing_coupons = Coupon.objects.filter(code__in=existing_codes)
                    if any(c.discount_type != 'fixed' for c in existing_coupons):
                        error_message = "Only fixed-amount coupons can be combined"

            if error_message is None:
                try:
                    CouponService(new_coupon).validate(
                        user=request.user, amount=subtotal, context=_coupon_context(request)
                    )
                except ValidationError as e:
                    error_message = str(e)

            if error_message is None:
                existing_codes.append(new_code)
                _set_applied_coupon_codes(request.session, existing_codes)

    totals = compute_cart_totals(
        user=request.user, subtotal=subtotal, codes=existing_codes,
        context=_coupon_context(request),
    )

    return render(request, 'shopping_cart/_coupon_result.html', {
        'error_message': error_message,
        'applied_coupons': totals['applied'],
        'total_price': subtotal,
        'total_discount': totals['total_discount'],
        'final_price': totals['final_price'],
        'max_coupons': MAX_COUPONS_PER_ORDER,
    })


@login_required
@require_POST
def remove_coupon(request, code=None):
    """Remove a single coupon (by code) or all coupons (if no code) from the session."""
    codes = _get_applied_coupon_codes(request.session)
    if code:
        codes = [c for c in codes if c != code]
        _set_applied_coupon_codes(request.session, codes)
    else:
        _clear_applied_coupons(request.session)
        codes = []

    # HTMX path: return refreshed coupon panel
    if request.headers.get('HX-Request'):
        cart = Cart(request)
        subtotal = _cart_subtotal(cart)
        totals = compute_cart_totals(
            user=request.user, subtotal=subtotal, codes=codes,
            context=_coupon_context(request),
        )
        return render(request, 'shopping_cart/_coupon_result.html', {
            'error_message': None,
            'applied_coupons': totals['applied'],
            'total_price': subtotal,
            'total_discount': totals['total_discount'],
            'final_price': totals['final_price'],
            'max_coupons': MAX_COUPONS_PER_ORDER,
        })

    return redirect('shopping_cart:cart_detail')


###################### Payment Process ###################


def payment_completed(request):
    return render(request, 'payment/completed.html')


def payment_canceled(request):
    return render(request, 'payment/canceled.html')




PENDING_ORDER_REF_SESSION_KEY = 'pending_order_ref'
PENDING_ORDER_RESUME_WINDOW = timedelta(minutes=30)


def _resume_pending_order(request):
    """A redirect back to the payment page for the order this checkout just
    created, or None.

    The first click on "Proceed to Payment" creates the order and empties the
    cart. A second click (or a reload, or the back button) used to arrive at an
    empty cart and get a bare 400 "No items in cart." page instead of the
    payment page, and the first request's redirect was lost with it. 19 of
    those on 23-24 Nov 2026; one customer gave up and never booked.
    """
    order_ref = request.session.get(PENDING_ORDER_REF_SESSION_KEY)
    if not order_ref:
        return None
    from boipa.utils import order_for_reference
    order = order_for_reference(order_ref)
    if (order is None or order.paid or order.user_id != request.user.id
            or not order.amount or order.amount <= 0
            or order.created < timezone.now() - PENDING_ORDER_RESUME_WINDOW):
        request.session.pop(PENDING_ORDER_REF_SESSION_KEY, None)
        return None
    logger.info(f"[Checkout] Repeat submit with empty cart; resuming {order_ref} for user {request.user.id}")
    return redirect('boipa:initiate_payment_session', order_ref=order_ref, total_price=str(order.amount))


@login_required
def payment_process(request):
    if 'cart' not in request.session or not request.session['cart']:
        resume = _resume_pending_order(request)
        if resume is not None:
            return resume
        messages.info(
            request,
            "Your cart is empty. If you have just paid, your booking is on your "
            "dashboard and a confirmation email is on its way.",
        )
        return redirect('shopping_cart:cart_detail')

    cart = Cart(request)
    cart_type = request.session.get(f"{settings.CART_SESSION_ID}_type", None)
    total_price = Decimal('0.00')

    # A lesson cart filled before the pause started must not be checked out
    # through it. Leave the items in place so the customer can pay once booking
    # reopens rather than losing their selection.
    if cart_type == 'lesson' and public_booking_paused(request):
        messages.error(request, booking_pause_notice())
        return redirect('shopping_cart:cart_detail')

    # Step 1: Create order based on cart type
    if cart_type == 'lesson':
        order = LessonOrder.objects.create(user=request.user)
        from utils.terms_utils import get_term_context_data
        from lessons_bookings.models import LessonEnrollment

        # The term was already determined when adding to cart, so we use the term stored in cart items
        # This ensures we book into the correct term based on enrollment status checked during cart_add
        try:
            total_price = process_order_items_from_cart(
                cart,
                LessonOrderItem,
                order,
                Product
            )
        except ValueError as exc:
            order.delete()
            messages.error(request, str(exc))
            return redirect('shopping_cart:cart_detail')
    elif cart_type == 'school':
        order = SchoolOrder.objects.create(user=request.user)
        try:
            total_price = process_order_items(cart, SchoolOrderItem, order, ScoLessons, get_current_sco_term)
        except ValueError as exc:
            order.delete()
            messages.error(request, str(exc))
            return redirect('shopping_cart:cart_detail')
    else:
        logger.warning(f"[Checkout] Cart with unknown type {cart_type!r} for user {request.user.id}")
        messages.error(request, "Something went wrong with your cart. Please add your classes again.")
        cart.clear()
        return redirect('shopping_cart:cart_detail')

    # Step 2: Handle any applied coupons from the session
    subtotal = total_price
    applied_codes = _get_applied_coupon_codes(request.session)
    remaining = subtotal

    if applied_codes:
        # Check every coupon before applying any of them. A coupon can lapse, be
        # spent elsewhere or hit its usage limit between the cart page and the
        # payment button. That used to be logged and skipped, which sent the
        # customer to the payment page owing more than the cart had quoted, with
        # nothing to explain the difference.
        preview = compute_cart_totals(
            user=request.user,
            subtotal=subtotal,
            codes=applied_codes,
            context=_coupon_context(request),
        )
        if preview['errors']:
            order.delete()
            # Keep whatever still validates so they only have to deal with the
            # coupon that actually went wrong.
            _set_applied_coupon_codes(
                request.session, [a['code'] for a in preview['applied']]
            )
            for err in preview['errors']:
                logger.warning(
                    "[Coupon] %s rejected at checkout: %s", err['code'], err['message']
                )
                messages.error(
                    request,
                    f"Coupon {err['code']} could no longer be applied: {err['message']} "
                    f"Your order has not been placed and you have not been charged.",
                )
            return redirect('shopping_cart:cart_detail')

        try:
            # reserve() prices each coupon in as a pending redemption; the
            # balance is only taken once the order is paid (coupons.signals).
            # One transaction so a failure on the second coupon leaves no stray
            # reservation from the first.
            with transaction.atomic():
                for code in applied_codes:
                    coupon = Coupon.objects.get(code=code)
                    discount = CouponService(coupon).reserve(
                        purchase_obj=order,
                        amount=subtotal,
                        user=request.user,
                        context=_coupon_context(request),
                        discount_cap=remaining,
                    )
                    remaining -= discount
                    # Populate legacy single-coupon field with the first applied coupon
                    if order.coupon_id is None:
                        order.coupon = coupon
                    logger.info(f"[Coupon] Applied {code} for €{discount} to order {order.id}")
        except (Coupon.DoesNotExist, ValidationError) as exc:
            # Lost a race between the check above and applying. Every redemption
            # in the block is rolled back, so nothing is half-spent.
            logger.error("[Coupon] Application failed at checkout: %s", exc)
            order.delete()
            messages.error(
                request,
                "We couldn't apply your coupon just now. Your order has not been "
                "placed and you have not been charged — please check your coupons "
                "and try again.",
            )
            return redirect('shopping_cart:cart_detail')

    total_price = remaining
    _clear_applied_coupons(request.session)

    # Step 3: Save the final amount and clear cart
    order.amount = total_price
    order.save()

    cart.clear()
    request.session['order_id'] = order.id
    order_ref = f"{cart_type}_{order.id}"
    request.session[PENDING_ORDER_REF_SESSION_KEY] = order_ref

    # Step 4: Check if payment is needed or if order is fully covered by coupon
    if total_price > 0:
        # Standard flow: redirect to BOIPA payment gateway
        return redirect('boipa:initiate_payment_session', order_ref=order_ref, total_price=str(total_price))
    else:
        # Zero-balance flow: order fully paid by coupon
        order.paid = True
        order.save()

        # Handle enrollment based on order type
        if cart_type == 'lesson':
            from lessons_orders.tasks import send_lesson_order_email
            handle_lessons_enrollment(order)
            send_lesson_order_email(order.id)

            return render(request, 'orders/order/created.html', {
                'order': order,
                'order_items': order.items.all(),
            })
        elif cart_type == 'school':
            from schools_bookings.utils.enrollment import handle_schools_enrollment
            from schools_orders.tasks import send_school_order_email
            handle_schools_enrollment(order)
            send_school_order_email(order.id)

            return render(request, 'orders/order/created.html', {
                'order': order,
                'order_items': order.items.all(),
            })
        else:
            return HttpResponse("Invalid cart type", status=400)


def process_order_items_from_cart(cart, OrderItemModel, order, ProductModel):
    """Process order items using term already stored in cart (determined during cart_add)"""
    total_price = Decimal('0.00')
    for item_key, item_data in cart.cart.items():
        product_id = item_data['product_id']
        product = get_object_or_404(ProductModel, id=product_id)
        swimling = get_object_or_404(Swimling, id=item_data['swimling_id'])
        quantity = item_data.get('quantity', 1)
        price = Decimal(item_data['price'])

        # Get term from cart item data (set during cart_add based on enrollment status)
        term_id = item_data.get('term_id')
        if not term_id:
            raise ValueError("We couldn't determine which term to book for right now. Please try again later.")

        term = get_object_or_404(Term, id=term_id)
        if ProductModel is Product:
            from lessons_bookings.utils.enrollment import already_enrolled
            if already_enrolled(swimling, product, term):
                raise ValueError(f"{swimling} is already booked into {product} for this term. "
                                 f"Please remove it from your cart.")

        OrderItemModel.objects.create(
            order=order,
            product=product,
            price=price,
            quantity=quantity,
            swimling=swimling,
            term=term,
        )
        total_price += price * quantity

    order.amount = total_price
    order.save()
    return total_price


def process_order_items(cart, OrderItemModel, order, ProductModel, get_term_func):
    total_price = Decimal('0.00')  # Initialize total_price
    for item_key, item_data in cart.cart.items():
        product_id = item_data['product_id']
        product = get_object_or_404(ProductModel, id=product_id)
        swimling = get_object_or_404(Swimling, id=item_data['swimling_id'])
        quantity = item_data.get('quantity', 1)
        price = Decimal(item_data['price'])

        term = get_term_func()
        if term is None:
            raise ValueError("We couldn't determine which term to book for right now. Please try again later.")
        if ProductModel is ScoLessons and product.is_full_in(term):
            raise ValueError(f"Sorry, {product} is full this term. Please remove it and choose another class.")

        OrderItemModel.objects.create(
            order=order,
            product=product,
            price=price,
            quantity=quantity,
            swimling=swimling,
            term=term,
        )
        total_price += price * quantity  # Add to total_price correctly

    order.amount = total_price  # Assign the total to the order
    order.save()
    return total_price  # Return the calculated total_price


def order_created(order_id):
    # Retrieve the order object based on the provided order_id
    order = Order.objects.get(id=order_id)
    # Not used yet might be necessary for emails etc..
    # Return a success message or any relevant data
    return f"Order {order_id} created successfully!"


def direct_order(request, swimling_id, school_id, active_term):
    """Takes a booking from the Swimling panel for a particular swimling in a particular school and allows
    the user to choose a course from that school."""
    swimling = get_object_or_404(Swimling, id=swimling_id)
    school = get_object_or_404(ScoSchool, id=school_id)
    term_instance = get_object_or_404(ScoTerm, pk=active_term)
    if request.method == 'POST':
        form = DirectOrderForm(request.POST, school_id=school_id)
        if form.is_valid():
            # Extract the selected course from the form
            selected_course = form.cleaned_data['lesson']
            total_price = selected_course.price  # Assuming the 'ScoLessons' model has a 'price' field
            term = term_instance
            # Create the main order
            order = SchoolOrder.objects.create(
                user=request.user,
                school=school,
                amount=total_price
            )

            # Create an order item associated with the order
            order_item = SchoolOrderItem.objects.create(
                order=order,
                swimling=swimling,
                product=selected_course,
                price=total_price,
                quantity=1,  # Assuming a quantity of 1 for simplicity
                term=term
            )

            # Check if payment is needed
            if total_price > 0:
                # Standard flow: redirect to BOIPA payment gateway
                order_ref = f"school_{order.id}"
                return redirect('boipa:initiate_payment_session', order_ref=order_ref, total_price=str(total_price))
            else:
                # Zero-balance flow: order fully paid (free or fully discounted)
                from schools_bookings.utils.enrollment import handle_schools_enrollment
                from schools_orders.tasks import send_school_order_email
                order.paid = True
                order.save()
                handle_schools_enrollment(order)
                send_school_order_email(order.id)

                return render(request, 'orders/order/created.html', {
                    'order': order,
                    'order_items': order.items.all(),
                })
    else:
        form = DirectOrderForm(school_id=school_id)

    return render(request, 'direct_order.html', {
        'form': form,
        'swimling': swimling,
        'school': school,
        'school_id': school_id
    })


@login_required
def rebooking_page(request):
    """Displays all swimlings with their current lessons, allowing multi-select rebooking."""
    phase_guard = _ensure_rebooking_open(request)
    if phase_guard:
        return phase_guard

    from utils.terms_utils import get_term_context_data
    from lessons_bookings.models import LessonEnrollment

    term_data = get_term_context_data()
    current_term = term_data.get('current_term')
    next_term = term_data.get('next_term')

    if not current_term or not next_term:
        messages.error(request, "Rebooking is not available at this time.")
        return redirect('swimling_dashboard:guardian_dashboard')

    # Get all swimlings for the current user
    swimlings = Swimling.objects.filter(guardian=request.user)

    # Build list of rebookable swimlings with their current lessons
    rebookable_items = []
    for swimling in swimlings:
        # Get current enrollments
        enrollments = LessonEnrollment.objects.filter(
            swimling=swimling,
            term=current_term
        ).select_related('lesson')

        for enrollment in enrollments:
            lesson = enrollment.lesson
            # Get prorated price for next term
            price = lesson.get_prorated_price(next_term)
            rebookable_items.append({
                'swimling': swimling,
                'lesson': lesson,
                'price': price,
            })

    if request.method == 'POST':
        # Get selected items from checkboxes
        selected_items = request.POST.getlist('selected_items')

        if not selected_items:
            messages.warning(request, "Please select at least one swimling to rebook.")
            return redirect('shopping_cart:rebooking_page')

        # Add each selected item to cart
        cart = Cart(request)
        added_count = 0

        for item_key in selected_items:
            # item_key format: "swimling_id_lesson_id"
            try:
                swimling_id, lesson_id = item_key.split('_')
                swimling = get_object_or_404(Swimling, id=swimling_id, guardian=request.user)
                lesson = get_object_or_404(Product, id=lesson_id)

                # Add to cart with next term for pricing
                cart.add(product=lesson, type='lesson', swimling_id=swimling.id, term=next_term)
                added_count += 1
            except (ValueError, Swimling.DoesNotExist, Product.DoesNotExist):
                continue

        if added_count > 0:
            messages.success(request, f"Successfully added {added_count} lesson(s) to your cart.")
            return redirect('shopping_cart:cart_detail')
        else:
            messages.error(request, "No valid items were added to the cart.")
            return redirect('shopping_cart:rebooking_page')

    return render(request, 'shopping_cart/rebooking_page.html', {
        'rebookable_items': rebookable_items,
        'next_term': next_term,
    })


@login_required
def review_rebooking(request, swimling_id, product_id):
    phase_guard = _ensure_rebooking_open(request)
    if phase_guard:
        return phase_guard

    """Displays the order details for review before confirming."""
    swimling = get_object_or_404(Swimling, id=swimling_id)
    lesson = get_object_or_404(Product, id=product_id)

    if swimling.guardian != request.user and not request.user.is_staff:
        messages.error(request, "You do not have permission to rebook for this swimling.")
        return redirect('swimling_dashboard:guardian_dashboard')

    if request.method == 'POST':
        # Redirect to the confirmation view
        return redirect('shopping_cart:confirm_rebooking', swimling_id=swimling_id, product_id=product_id)

    return render(request, 'shopping_cart/direct_rebooking.html', {
        'swimling': swimling,
        'lesson': lesson,
    })


@login_required
def direct_rebooking(request, swimling_id, product_id):
    phase_guard = _ensure_rebooking_open(request)
    if phase_guard:
        return phase_guard

    """Handles the final order submission and initiates the payment process."""
    swimling = get_object_or_404(Swimling, id=swimling_id)
    lesson = get_object_or_404(Product, id=product_id)

    if swimling.guardian != request.user and not request.user.is_staff:
        messages.error(request, "You do not have permission to rebook for this swimling.")
        return redirect('swimling_dashboard:guardian_dashboard')

    if request.method == 'POST':
        next_term = get_next_term()
        print('term', next_term)

        if next_term is None:
            messages.error(request, "We couldn't determine the upcoming term for this rebooking. Please try again later.")
            return redirect('swimling_dashboard:guardian_dashboard')

        from lessons_bookings.utils.enrollment import already_enrolled
        if already_enrolled(swimling, lesson, next_term):
            messages.error(request, f"{swimling} is already booked into {lesson} for next term.")
            return redirect('swimling_dashboard:guardian_dashboard')

        # Use prorated price if term has started, otherwise full price
        total_price = lesson.get_prorated_price(next_term)

        # Create the main order
        order = LessonOrder.objects.create(
            user=request.user,
            amount=total_price
        )

        # Create an order item associated with the order
        order_item = LessonOrderItem.objects.create(
            order=order,
            swimling=swimling,
            product=lesson,
            price=total_price,
            quantity=1,  # Assuming a quantity of 1 for simplicity
            term=next_term
        )

        # Check if payment is needed
        if total_price > 0:
            # Standard flow: redirect to BOIPA payment gateway
            order_ref = f"lesson_{order.id}"
            return redirect('boipa:initiate_payment_session', order_ref=order_ref, total_price=str(total_price))
        else:
            # Zero-balance flow: order fully paid (free or fully discounted)
            from lessons_orders.tasks import send_lesson_order_email
            order.paid = True
            order.save()
            handle_lessons_enrollment(order)
            send_lesson_order_email(order.id)

            return render(request, 'orders/order/created.html', {
                'order': order,
                'order_items': order.items.all(),
            })

    # Optionally handle GET requests or any other logic
    return redirect('shopping_cart:review_rebooking', swimling_id=swimling_id, product_id=product_id)


# Show order first
def review_waiting_list_booking(request, swimling_id, product_id):
    """Displays the order details for review before confirming for waiting list bookings."""
    swimling = get_object_or_404(Swimling, id=swimling_id)
    lesson = get_object_or_404(Product, id=product_id)

    if request.method == 'POST':
        # Redirect to the confirmation view
        return redirect('shopping_cart:confirm_waiting_list_booking', swimling_id=swimling_id, product_id=product_id)

    return render(request, 'shopping_cart/review_waiting_list_booking.html', {
        'swimling': swimling,
        'lesson': lesson,
    })


def confirm_waiting_list_booking(request, swimling_id, product_id):
    """Handles the final order submission and initiates the payment process for waiting list bookings."""
    swimling = get_object_or_404(Swimling, id=swimling_id)
    lesson = get_object_or_404(Product, id=product_id)

    # This path skips the cart entirely — it writes an order and goes straight to
    # BOIPA — so it needs its own pause gate. Joining a waiting list stays open
    # throughout; it is turning a place into a paid booking that waits.
    if public_booking_paused(request):
        messages.error(request, booking_pause_notice())
        return redirect('swimling_dashboard:guardian_dashboard')

    if request.method == 'POST':
        current_term = get_current_term()
        print('term', current_term)

        if current_term is None:
            messages.error(request, "We couldn't find an active term for this booking. Please try again later.")
            return redirect('shopping_cart:review_waiting_list_booking', swimling_id=swimling_id, product_id=product_id)

        from lessons_bookings.utils.enrollment import already_enrolled
        if already_enrolled(swimling, lesson, current_term):
            messages.error(request, f"{swimling} is already booked into {lesson} this term.")
            return redirect('swimling_dashboard:guardian_dashboard')

        # Use prorated price if term has started, otherwise full price
        total_price = lesson.get_prorated_price(current_term)

        # Create the main order
        order = LessonOrder.objects.create(
            user=request.user,
            amount=total_price
        )

        # Create an order item associated with the order
        order_item = LessonOrderItem.objects.create(
            order=order,
            swimling=swimling,
            product=lesson,
            price=total_price,
            quantity=1,  # Assuming a quantity of 1 for simplicity
            term=current_term  # Use current term for waiting list bookings
        )

        # Check if payment is needed
        if total_price > 0:
            # Standard flow: redirect to BOIPA payment gateway
            order_ref = f"lesson_{order.id}"
            return redirect('boipa:initiate_payment_session', order_ref=order_ref, total_price=str(total_price))
        else:
            # Zero-balance flow: order fully paid (free or fully discounted)
            from lessons_orders.tasks import send_lesson_order_email
            order.paid = True
            order.save()
            handle_lessons_enrollment(order)
            send_lesson_order_email(order.id)

            return render(request, 'orders/order/created.html', {
                'order': order,
                'order_items': order.items.all(),
            })

    # Optionally handle GET requests or any other logic
    return redirect('shopping_cart:review_waiting_list_booking', swimling_id=swimling_id, product_id=product_id)
