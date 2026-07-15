/* Dio Platform — minimal JS for HTMX enhancements */

// Auto-strip @ from domain input if user types full email
document.addEventListener('DOMContentLoaded', () => {
    const domainInput = document.getElementById('domain');
    if (domainInput) {
        domainInput.addEventListener('input', (e) => {
            const val = e.target.value;
            if (val.includes('@')) {
                e.target.value = val.split('@')[1] || '';
            }
        });
    }
});
