document.addEventListener('DOMContentLoaded', () => {
    // Opening/closing modal code
    const modal = document.getElementById("alloc-modal-approve");
    const modalReject = document.getElementById("alloc-modal-reject");
    const modalContact = document.getElementById("alloc-modal-contact");
    const closeButton = document.getElementById("close-btn");
    const approveBtn = document.getElementById("approve-btn");
    const rejectBtn = document.getElementById("reject-btn");
    const contactBtn = document.getElementById("contact-btn");
    const closeBtnReject = document.getElementById("close-btn-reject");
    const closeBtnContact = document.getElementById("close-btn-contact");
    approveBtn.addEventListener("click", function () {
        modal.style.display = "block";
    });
    rejectBtn.addEventListener("click", function () {
        modalReject.style.display = "block";
    });
    contactBtn.addEventListener("click", function () {
        modalContact.style.display = "block";
    });

    closeButton.addEventListener("click", function () {
        modal.style.display = "none";
    });
    closeBtnReject.addEventListener("click", function () {
        modalReject.style.display = "none";
    });
    closeBtnContact.addEventListener("click", function () {
        modalContact.style.display = "none";
    });

    window.onclick = function(event) {
        if (event.target == modal) {
            modal.style.display = "none";
        }
        if (event.target == modalContact) { 
            modalContact.style.display = "none"
        }
        if (event.target == modalReject) {
            modalReject.style.display = "none";
        }
    }      

    // Setting defaults on form
    const inputStartDate = document.getElementById("alloc-start-date");
    const today = new Date();
    inputStartDate.value = today.toISOString().split('T')[0];

    const inputEndDate = document.getElementById("alloc-end-date");
    const sixMonthsLater = new Date();
    sixMonthsLater.setMonth((today.getMonth() + 6) % 12);
    sixMonthsLater.setFullYear(today.getFullYear() + ((today.getMonth() + 6) >= 12 ? 1 : 0));
    if (sixMonthsLater.getDate() !== today.getDate()) {
        sixMonthsLater.setDate(0); // Set to the last day of the previous month
    }
    inputEndDate.value = sixMonthsLater.toISOString().split('T')[0];

    const tierSelect = document.getElementById("alloc-tier");
    const inputComputeAllocated = document.getElementById("alloc-compute-allocated");
    const inputMaxPendingSus = document.getElementById("alloc-max-pending-sus");
    const inputMaxActiveSus = document.getElementById("alloc-max-active-sus");
    const resourceGroups = document.getElementById("alloc-resource-groups");
    tierSelect.addEventListener("change", function () {
        const tier = tierSelect.selectedOptions[0].dataset;
        if (tier.sus) {
            inputComputeAllocated.value = tier.sus;
        }
        inputMaxPendingSus.value = tier.pending;
        inputMaxActiveSus.value = tier.active;
        if (resourceGroups) {
            const groupIds = tier.groups ? tier.groups.split(",") : [];
            resourceGroups.querySelectorAll("input").forEach(input => {
                input.checked = groupIds.includes(input.value);
            });
        }
    });

    // Handling for prefilled responses
    const decisionSummary = document.getElementById("idDecisionSummary")

    function formatDateLong(isoDate) {
        if (!isoDate) return '<Month> <Day>, <Year>';
        const [year, month, day] = isoDate.split('-').map(Number);
        return new Date(year, month - 1, day).toLocaleDateString('en-US', {
            month: 'long', day: 'numeric', year: 'numeric'
        });
    }

    function updateDecisionSummary() {
        const selectedType = typeSelect.value;
        const activeEndDateEl = document.getElementById('active-alloc-end-date');
        const activeEndDate = activeEndDateEl ? activeEndDateEl.value : '';
        const formattedActiveEnd = formatDateLong(activeEndDate);

        if (selectedType == 'new') {
            decisionSummary.value = allocationNewApproval;
        } else if (selectedType == 'renewal') {
            decisionSummary.value = allocationRenewalApproval.replace('<Month> <Day>, <Year>', formattedActiveEnd);
            if (activeEndDate) {
                inputStartDate.value = activeEndDate;
                const [year, month, day] = activeEndDate.split('-').map(Number);
                const endDateObj = new Date(year, month - 1 + 6, day);
                if (endDateObj.getMonth() !== (month - 1 + 6) % 12) {
                    endDateObj.setDate(0); // snap to last day of intended month on overflow
                }
                const ey = endDateObj.getFullYear(), em = endDateObj.getMonth() + 1, ed = endDateObj.getDate();
                inputEndDate.value = `${ey}-${String(em).padStart(2, '0')}-${String(ed).padStart(2, '0')}`;
            }
        } else if (selectedType == 'recharge') {
            decisionSummary.value = allocationRechargeApproval.replace('<Month> <Day>, <Year>', formattedActiveEnd);
            if (activeEndDate) {
                inputStartDate.value = today.toISOString().split('T')[0];
                inputEndDate.value = activeEndDate;
            }
        } else {
            decisionSummary.value = "";
        }
    }
    const typeSelect = document.getElementById("allocationApprovalType")
    typeSelect.addEventListener("change", updateDecisionSummary);

    function formatErrors(errors) {
        return Object.entries(errors)
            .map(([field, message]) => `- ${field.charAt(0).toUpperCase() + field.slice(1)}: ${message}`)
            .join("\n");
    }    

    const approveSubmitBtn = document.getElementById("approve-submit-btn");
    approveSubmitBtn.addEventListener("click", function () {
        let payload = {
            "status": "approved",
            "dateReviewed": new Date().toISOString().split("T")[0],
            "start": inputStartDate.value,
            "end": inputEndDate.value,
            "decisionSummary": document.getElementById("idDecisionSummary").value,
            "computeAllocated": parseInt(inputComputeAllocated.value),
            "tierId": tierSelect.value ? parseInt(tierSelect.value) : null,
            "maxPendingSus": parseInt(inputMaxPendingSus.value),
            "maxActiveSus": parseInt(inputMaxActiveSus.value),
            "resourceGroupIds": resourceGroups
                ? Array.from(resourceGroups.querySelectorAll("input:checked"), i => parseInt(i.value))
                : null,
            "project": document.getElementById("chargeCode").value,
            "requestorId": document.getElementById("requestorId").value,
            "id": document.getElementById("allocationId").value,
        }
        fetch("/admin/allocations/approval/", {
            method: "POST",
            headers: {
                'Accept': 'application/json',
                'Content-Type': 'application/x-www-form-urlencoded',
                "X-CSRFToken": document.querySelector('[name=csrfmiddlewaretoken]').value,
            },
            body: JSON.stringify(payload)
        })
        .then( res => res.json())
        .then( res => {
            if(res.status == "error"){
                console.error(res.errors)
                alert(`Error approving allocation:\n${formatErrors(res.errors)}`)
            } else {
                alert("Approved allocation")
                location.reload(); // Refresh admin form
            }
        });
    });

    const rejectSubmitBtn = document.getElementById("reject-submit-btn");
    rejectSubmitBtn.addEventListener("click", function () {
        let payload = {
            "status": "Rejected",
            "dateReviewed": new Date().toISOString().split("T")[0],
            "decisionSummary": document.getElementById("idDecisionSummaryReject").value,
            "project": document.getElementById("chargeCode").value,
            "requestorId": document.getElementById("requestorId").value,
            "id": document.getElementById("allocationId").value,
            "start": null,
            "end": null,
            "computeAllocated": null,
        }

        fetch("/admin/allocations/approval/", {
            method: "POST",
            headers: {
                'Accept': 'application/json',
                'Content-Type': 'application/x-www-form-urlencoded',
                "X-CSRFToken": document.querySelector('[name=csrfmiddlewaretoken]').value,
            },
            body: JSON.stringify(payload)
        })
        .then( res => res.json())
        .then( res => {
            if(res.status == "error"){
                console.error(res.errors)
                alert(`Error reject allocation:\n${formatErrors(res.errors)}`)
            } else {
                alert("Rejected allocation")
                location.reload(); // Refresh admin form
            }
        });
    });

    const contactSubmitBtn = document.getElementById("contact-submit-btn")
    const inputContactMessage = document.getElementById("idContactMessage")
    contactSubmitBtn.addEventListener("click", function(){
        let message = inputContactMessage.value
        let payload = {
            "allocation": {
                "status": document.getElementById("allocationStatus").value,
                "id": document.getElementById("allocationId").value,
            },
            "rt": {
                "requestor": document.getElementById("piEmail").value, // pi email should be ticket requestor
                "problem_description": message, 
            },
        }
        fetch("/admin/allocations/contact/", {
            method: "POST",
            headers: {
                'Accept': 'application/json',
                'Content-Type': 'application/x-www-form-urlencoded',
                "X-CSRFToken": document.querySelector('[name=csrfmiddlewaretoken]').value,
            },
            body: JSON.stringify(payload)
        })
        .then( res => res.json())
        .then( res => {
            if(res.status == "error"){
                alert(`Error contacting PI:\n${formatErrors(res.errors)}`)
            } else {
                alert(`Successfully contacted PI.`)
                location.reload(); // Refresh admin form
            }
        });
    })
});
