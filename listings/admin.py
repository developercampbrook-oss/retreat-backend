import os
from datetime import date

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.shortcuts import render
from django.urls import path, reverse
from .models import (
    RehabCenter, TreatmentType, Amenity,
    RehabCenterPhoto, RehabCenterTeamMember, RehabCenterAboutSection, RehabCenterFAQ,
    SURROUNDING_CHOICES, TREATMENT_CHOICES, PATIENT_PROFILE_CHOICES,
    MAIN_FACILITIES_CHOICES, IN_ROOM_FACILITIES_CHOICES,
    CENTER_FACILITIES_CHOICES, ACTIVITIES_CHOICES, LANGUAGE_CHOICES,
)
from . import sheet_io


class MultiCheckboxWidget(forms.CheckboxSelectMultiple):
    pass


class MultiCheckboxField(forms.MultipleChoiceField):
    widget = MultiCheckboxWidget


class RehabCenterAdminForm(forms.ModelForm):
    languages = MultiCheckboxField(choices=LANGUAGE_CHOICES, required=False)
    surroundings = MultiCheckboxField(choices=SURROUNDING_CHOICES, required=False)
    treatments = MultiCheckboxField(choices=TREATMENT_CHOICES, required=False)
    patient_profiles = MultiCheckboxField(choices=PATIENT_PROFILE_CHOICES, required=False)
    main_facilities = MultiCheckboxField(choices=MAIN_FACILITIES_CHOICES, required=False)
    in_room_facilities = MultiCheckboxField(choices=IN_ROOM_FACILITIES_CHOICES, required=False)
    center_facilities = MultiCheckboxField(choices=CENTER_FACILITIES_CHOICES, required=False)
    activities = MultiCheckboxField(choices=ACTIVITIES_CHOICES, required=False)
    treatment_types = forms.ModelMultipleChoiceField(  # ← add this
        queryset=TreatmentType.objects.all().order_by('category', 'name'),
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label='Treatment Types'
    )

    class Meta:
        model = RehabCenter
        fields = '__all__'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Pre-populate checkboxes from JSON fields
        instance = kwargs.get('instance')
        if instance:
            for field in ['languages', 'surroundings', 'treatments', 'patient_profiles',
                          'main_facilities', 'in_room_facilities', 'center_facilities', 'activities']:
                self.initial[field] = getattr(instance, field, [])

    def clean_languages(self):
        return self.cleaned_data.get('languages', [])

    def clean_surroundings(self):
        return self.cleaned_data.get('surroundings', [])

    def clean_treatments(self):
        return self.cleaned_data.get('treatments', [])

    def clean_patient_profiles(self):
        return self.cleaned_data.get('patient_profiles', [])

    def clean_main_facilities(self):
        return self.cleaned_data.get('main_facilities', [])

    def clean_in_room_facilities(self):
        return self.cleaned_data.get('in_room_facilities', [])

    def clean_center_facilities(self):
        return self.cleaned_data.get('center_facilities', [])

    def clean_activities(self):
        return self.cleaned_data.get('activities', [])


class SheetImportForm(forms.Form):
    sheet_url = forms.URLField(
        required=False, label='Google Sheet URL',
        help_text='The sheet must be shared as "Anyone with the link can view".')
    csv_file = forms.FileField(
        required=False, label='...or upload a CSV file',
        help_text='A CSV exported from this site, or saved from the sheet. Used instead of the URL.')
    dry_run = forms.BooleanField(
        required=False, initial=True, label='Dry run (preview only, change nothing)')
    with_photos = forms.BooleanField(
        required=False, initial=False, label='Also download photos',
        help_text='Slow: every photo is fetched during the request. Keep it off for big sheets and '
                  'use the import_centers_from_sheet command for photos instead.')


class PhotoInline(admin.TabularInline):
    model = RehabCenterPhoto
    extra = 1


class TeamMemberInline(admin.TabularInline):
    model = RehabCenterTeamMember
    extra = 1


class FAQInline(admin.StackedInline):
    model = RehabCenterFAQ
    extra = 0


class AboutSectionInline(admin.TabularInline):
    model = RehabCenterAboutSection
    extra = 1


@admin.register(RehabCenter)
class RehabCenterAdmin(admin.ModelAdmin):
    form = RehabCenterAdminForm
    list_display = ['name', 'district', 'state', 'centre_type', 'price_range']
    list_filter = ['centre_type', 'price_range', 'state']
    search_fields = ['name', 'district', 'state', 'mobile', 'email']
    prepopulated_fields = {'slug': ('name',)}
    inlines = [PhotoInline, TeamMemberInline, AboutSectionInline, FAQInline]
    change_list_template = 'admin/listings/rehabcenter/change_list.html'
    actions = ['export_selected_csv']

    # ── import / export ──
    def get_urls(self):
        wrap = self.admin_site.admin_view
        return [
            path('import-sheet/', wrap(self.import_sheet_view), name='listings_rehabcenter_import'),
            path('export-csv/', wrap(self.export_csv_view), name='listings_rehabcenter_export'),
        ] + super().get_urls()

    def _csv_response(self, request, queryset):
        rows = sheet_io.centers_to_rows(
            queryset, base_url=request.build_absolute_uri('/').rstrip('/'))
        resp = HttpResponse(sheet_io.rows_to_csv(rows), content_type='text/csv; charset=utf-8')
        resp['Content-Disposition'] = f'attachment; filename="rehab-centers-{date.today()}.csv"'
        return resp

    def export_csv_view(self, request):
        if not self.has_view_permission(request):
            raise PermissionDenied
        return self._csv_response(request, RehabCenter.objects.all())

    @admin.action(description='Export selected centres as CSV')
    def export_selected_csv(self, request, queryset):
        return self._csv_response(request, queryset)

    def import_sheet_view(self, request):
        if not (self.has_add_permission(request) and self.has_change_permission(request)):
            raise PermissionDenied
        result, log = None, []
        if request.method == 'POST':
            form = SheetImportForm(request.POST, request.FILES)
            if form.is_valid():
                cd = form.cleaned_data
                try:
                    if cd['csv_file']:
                        text = cd['csv_file'].read().decode('utf-8-sig')
                    else:
                        url = cd['sheet_url'] or os.environ.get('GOOGLE_SHEET_URL', '')
                        if not url:
                            raise sheet_io.SheetError('Enter a sheet URL or upload a CSV file.')
                        text = sheet_io.fetch_sheet_csv(url)
                    result = sheet_io.import_csv_text(
                        text, dry_run=cd['dry_run'], with_photos=cd['with_photos'], log=log.append)
                    if cd['dry_run']:
                        messages.info(request, 'Dry run: nothing was saved. Untick it to import for real.')
                except (sheet_io.SheetError, UnicodeDecodeError) as e:
                    messages.error(request, str(e))
        else:
            form = SheetImportForm(initial={'sheet_url': os.environ.get('GOOGLE_SHEET_URL', '')})
        ctx = {
            **self.admin_site.each_context(request), 'opts': self.model._meta,
            'title': 'Import centres from a sheet or CSV', 'form': form, 'result': result,
            'log': log, 'changelist_url': reverse('admin:listings_rehabcenter_changelist'),
        }
        return render(request, 'admin/listings/rehabcenter/import_sheet.html', ctx)

    fieldsets = (
        ('Basic Information', {
            'fields': ('name', 'slug', 'mobile', 'mobile_alternate', 'email', 'website', 'whatsapp')
        }),
        ('Location', {
            'fields': ('district', 'state', 'city', 'address', 'pincode', 'google_maps_url', 'lat', 'lng')
        }),
        ('Centre Details', {
            'fields': ('centre_type', 'certified_from', 'about', 'short_description')
        }),
        ('Program Details', {
            'fields': ('experience_years', 'program_duration_min', 'program_duration_max', 'occupancy', 'price_range')
        }),
        ('Languages', {
            'fields': ('languages',)
        }),
        ('Surroundings', {
            'fields': ('surroundings',)
        }),
        ('Treatments', {          # ← add this
        'fields': ('treatment_types',)
        }),
        ('Patient Profile', {
            'fields': ('patient_profiles',)
        }),
        ('Main Facilities', {
            'fields': ('main_facilities',)
        }),
        ('In-Room Facilities', {
            'fields': ('in_room_facilities',)
        }),
        ('Center Facilities', {
            'fields': ('center_facilities',)
        }),
        ('Activities', {
            'fields': ('activities',)
        }),
        ('Additional', {
            'fields': ('therapies', 'videos')
        }),
        ('SEO', {
            'fields': ('seo_title', 'seo_description'),
            'classes': ('collapse',)
        }),
    )


@admin.register(TreatmentType)
class TreatmentTypeAdmin(admin.ModelAdmin):
    list_display = ['name', 'slug', 'category']
    prepopulated_fields = {'slug': ('name',)}


@admin.register(Amenity)
class AmenityAdmin(admin.ModelAdmin):
    list_display = ['name', 'slug']
    prepopulated_fields = {'slug': ('name',)}