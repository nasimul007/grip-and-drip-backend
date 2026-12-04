from django.contrib import admin
from django.utils.html import format_html
from .models import ContactMessage, NewsletterSubscriber


@admin.register(ContactMessage)
class ContactMessageAdmin(admin.ModelAdmin):
    list_display = ("name", "phone", "whatsapp", "email", "subject", "is_read", "created_at")
    list_filter = ("is_read", "created_at")
    search_fields = ("name", "phone", "email", "subject")
    readonly_fields = ("name", "phone", "whatsapp", "email", "subject", "message", "created_at")

    @admin.display(description="WhatsApp")
    def whatsapp(self, obj):
        if not obj.phone:
            return "-"
        return format_html('<a href="https://wa.me/88{}" target="_blank" rel="noopener">Chat</a>', obj.phone)


@admin.register(NewsletterSubscriber)
class NewsletterSubscriberAdmin(admin.ModelAdmin):
    list_display = ("email", "is_active", "subscribed_at")
    list_filter = ("is_active",)
    search_fields = ("email",)
