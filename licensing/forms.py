from django import forms


class LicenseActivationUploadForm(forms.Form):
    license_file = forms.FileField(
        label='ملف الترخيص المفعل',
        help_text='قم برفع ملف الترخيص المخصص (.lic أو .licreq).',
        widget=forms.ClearableFileInput(attrs={'class': 'form-control', 'accept': '.lic,.licreq'}),
    )
